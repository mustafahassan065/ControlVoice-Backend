"""
Voice Control AI Academy  (ONE backend file)  ->  routes/academy.py
Add to main.py:
    from routes import academy
    app.include_router(academy.router)

Everything configurable (session length, attempts, pass rules) is in CONFIG below.
All lessons are open from day one. Progress is saved automatically. The ONLY requirement for the certificate is passing
the final assessment = knowledge quiz (GET/POST /academy/quiz) + spoken assessment with Rina (lesson 9).
Uses the SAME Rina avatar as /live-coach (TAVUS_REPLICA_ID + TAVUS_API_KEY), but starts its own
lesson-specific conversation. The existing live-coach code is not touched.

ENV (already exist): TAVUS_API_KEY, TAVUS_REPLICA_ID, OPENAI_API_KEY, FROM_EMAIL, FRONTEND_URL, STRIPE_SECRET_KEY
NEW ENV:  ACADEMY_STRIPE_WEBHOOK_SECRET   signing secret of the webhook  https://<api>/academy/stripe-webhook
          ACADEMY_STRIPE_PRICE_ID         optional: a $69 one-time Price id (otherwise the price is created inline from CONFIG)
          ACADEMY_COMP_EMAILS             optional: comma-separated emails that get full access without paying (owner, testers)
          ELEVENLABS_API_KEY              optional: lets the server create any missing demo recording by itself (see /academy/demo)
          DEMO_AUDIO_DIR                  optional: folder that holds lesson-N-flat.mp3 / lesson-N-guided.mp3
needs:   pip install reportlab pypdf

ACCESS MODEL
  free   : Lesson 1 (learn, watch and listen, practise independently, summary, 8 pages of the book). NO live Rina session.
  paid   : $69 one-time -> all 9 lessons, Rina (2 attempts per lesson, 2 minutes each), final assessment (3 minutes), quiz,
           certificate, the whole book. Rina sessions stay valid for 90 days from the payment; the lessons stay for life.
  Every restriction and every limit is enforced HERE (the page only shows it). A free user can never start a Tavus session.
"""
import base64
import hmac
import html as _html
import hashlib
import io
import smtplib
import ssl
import threading
from email.message import EmailMessage
import json
import os
import random
import secrets
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional

import httpx
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel
from sqlalchemy import Column, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint, func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

import models
from auth import get_current_user
from database import engine, get_db

router = APIRouter(prefix="/academy", tags=["academy"])

# ════════════════════════════════════════════════════════════════════════════
#  CONFIG
# ════════════════════════════════════════════════════════════════════════════
CONFIG = {
    "sessionSeconds": {"default": 120, 9: 180},   # max length of one Rina practice: 2 minutes (lesson 9 = final assessment: 3 minutes)
    "maxSessionsPerLesson": 2,                    # Rina attempts per lesson (independent practice is unlimited)
    "maxAssessmentSessions": 3,                   # attempts at the final spoken assessment (3 minutes each)
    "priceUsd": 69,                               # one-time price of the full Academy
    "coachingDays": 90,                           # Rina sessions stay valid this long after the payment
    "freeLessons": [1],                           # lessons (without Rina) open to everybody who signs up
    "minSessionSeconds": int(os.getenv("ACADEMY_MIN_SECONDS", "10")),   # only a sanity floor: the lesson is judged on what the student said, not on the clock
    "minStudentWords": int(os.getenv("ACADEMY_MIN_WORDS", "5")),        # one clear sentence is enough
    "connectSlack": 60,                           # seconds the student may need to connect before the clock starts (Rina stops by herself after that)                         # he must really have spoken
    "quiz": {"passPercent": 80},                  # knowledge quiz pass mark (10 questions -> 8 correct)
    "assessment": {"minWords": 50, "passCriteria": 3},   # of 5 criteria (pitch, tempo, pauses, emotion, clarity)
    "programName": "Voice Control AI Academy",
}
CORE = list(range(1, 10))
GRACE = 20


# ════════════════════════════════════════════════════════════════════════════
#  TABLES (auto-created)
# ════════════════════════════════════════════════════════════════════════════
class AcademyProgress(models.Base):
    __tablename__ = "academy_progress"
    __table_args__ = (UniqueConstraint("user_id", "lesson", name="uq_academy_progress"),)
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    lesson = Column(Integer, nullable=False)
    status = Column(String, default="in_progress")  # in_progress | completed
    watched = Column(Integer, default=0)
    practised = Column(Integer, default=0)
    started_at = Column(DateTime(timezone=True), server_default=func.now())
    completed_at = Column(DateTime(timezone=True), nullable=True)


class AcademySession(models.Base):
    __tablename__ = "academy_sessions"
    id = Column(String, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    lesson = Column(Integer, nullable=False)
    status = Column(String, default="starting")  # starting | active | ended | done | failed
    started_at = Column(DateTime(timezone=True), server_default=func.now())
    ended_at = Column(DateTime(timezone=True), nullable=True)
    max_seconds = Column(Integer, default=0)
    seconds = Column(Integer, default=0)
    conversation_id = Column(String, nullable=True)
    url = Column(String, nullable=True)
    summary = Column(Text, nullable=True)  # JSON
    completed_lesson = Column(Integer, nullable=True)
    finalising = Column(Integer, default=0)


class AcademyCertificate(models.Base):
    __tablename__ = "academy_certificates"
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, unique=True)
    number = Column(String, unique=True, nullable=False)
    student_name = Column(String, nullable=False)
    issued_at = Column(DateTime(timezone=True), nullable=False)


class AcademyQuizAttempt(models.Base):
    __tablename__ = "academy_quiz_attempts"
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    score = Column(Integer, nullable=False)
    total = Column(Integer, nullable=False)
    passed = Column(Integer, default=0)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class AcademyAccess(models.Base):
    """One row per paying student. Created by /academy/claim (return from Stripe) or by the Stripe webhook, whichever comes first."""
    __tablename__ = "academy_access"
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, unique=True, index=True)
    status = Column(String, default="paid")          # paid | refunded
    stripe_session_id = Column(String, nullable=True, index=True)
    payment_intent = Column(String, nullable=True, index=True)
    amount = Column(Integer, default=0)              # cents
    currency = Column(String, default="usd")
    paid_at = Column(DateTime(timezone=True), nullable=False)


for _t in (AcademyProgress.__table__, AcademySession.__table__, AcademyCertificate.__table__, AcademyQuizAttempt.__table__, AcademyAccess.__table__):
    _t.create(bind=engine, checkfirst=True)


# ════════════════════════════════════════════════════════════════════════════
#  LESSONS  (what Rina needs to know: from the Academy Student Course)
# ════════════════════════════════════════════════════════════════════════════
LESSONS = {
    1: dict(title="The Power of a Pause", goal="Build anticipation by pausing just before the most important message.",
            question="What is one lesson you learned the hard way that you wish you had known earlier?",
            text="Scenario: he is delivering the opening of a motivational speech. Rina asks: \"What is one lesson you learned the hard way that you wish you had known earlier?\" He answers in his own words. Example of the technique (do not give it to him as an answer): \"The biggest mistake I ever made ‖ was believing I wasn't good enough.\"",
            evaluate="the timing and duration of his pauses: does he pause just before revealing his most important message, is the silence long enough (about one to two seconds) to build anticipation, and are the pauses deliberate rather than hesitant or filled with 'um'.",
            flow="Set the scene: he is opening a motivational speech. Ask exactly the question on the screen and listen. Give feedback on the timing and duration of his pauses only. Model the technique with a short example of your own, then ask him to answer again, pausing just before his most important message.",
            greeting="Hi {name}. Imagine you are delivering the opening of a motivational speech. Here is my question: what is one lesson you learned the hard way that you wish you had known earlier? Answer in your own words, and pause just before your most important message."),
    2: dict(title="How Pitch Changes Meaning", goal="Use a falling ending to communicate conviction.",
            question="Why do you believe you're ready to take on a leadership role?",
            text="Scenario: he is being interviewed for a leadership position. Rina asks: \"Why do you believe you're ready to take on a leadership role?\" He answers in his own words, using a controlled falling intonation at the end of his key statements.",
            evaluate="the direction of his pitch at the end of his statements: falling endings communicate confidence and conviction, rising endings on statements communicate uncertainty. Judge the delivery only, never the content of his answer.",
            flow="Set the scene: a job interview for a leadership position. Ask exactly the question on the screen and listen. Tell him which of his statements ended with a fall and which rose. Demonstrate a falling ending on one of his own statements, then ask him to answer again with controlled falling endings.",
            greeting="Hi {name}. Imagine you are being interviewed for a leadership position. My question is: why do you believe you're ready to take on a leadership role? Answer in your own words, and let your key statements end with a controlled falling pitch."),
    3: dict(title="Stress the Word That Matters", goal="Give the most important information greater vocal prominence.",
            question="What is your greatest professional achievement, and what made it particularly significant?",
            text="Scenario: he is attending a job interview. Rina asks: \"What is your greatest professional achievement, and what made it particularly significant?\" He answers in his own words and gives the most important information greater vocal prominence.",
            evaluate="sentence stress and emphasis: does the key information (for example the number, the result, the time saved) stand out through pitch, duration and intensity while the words around it stay lighter.",
            flow="Set the scene: a job interview. Ask exactly the question on the screen and listen. Tell him which word or phrase stood out and which key piece of information did not get enough prominence. Demonstrate the stress on his own key phrase, then ask him to answer again.",
            greeting="Hi {name}. Imagine you are attending a job interview. My question is: what is your greatest professional achievement, and what made it particularly significant? Answer in your own words, and give the most important information greater vocal prominence."),
    4: dict(title="Pace and Rhythm", goal="Organise your thoughts into groups with a natural rhythm.",
            question="How do you approach a challenging project?",
            text="Scenario: he is attending a job interview. Rina asks: \"How do you approach a challenging project?\" He answers in his own words, organising his thoughts into meaningful groups, keeping a natural rhythm and pausing briefly between ideas.",
            evaluate="pace, rhythm and pauses: are his ideas grouped into thought groups, do the words inside a group flow together, is there a brief pause between groups, and is the overall pace comfortable (neither rushed nor halting).",
            flow="Set the scene: a job interview. Ask exactly the question on the screen and listen. Give feedback on his pace, rhythm and pauses only. Demonstrate grouping with a short example of your own, then ask him to answer again.",
            greeting="Hi {name}. Imagine you are attending a job interview. My question is: how do you approach a challenging project? Answer in your own words, organise your thoughts into groups, and pause briefly between ideas."),
    5: dict(title="Express Genuine Joy", goal="Express joy naturally through pitch variation and vocal energy.",
            question="Can you tell me about a moment when something you had been hoping for finally came true?",
            text="Scenario: he thinks of a moment when he received wonderful news. Rina asks: \"Can you tell me about a moment when something you had been hoping for finally came true?\" He shares the experience in his own words and lets his voice reflect the joy he felt.",
            evaluate="pitch variation, vocal energy and expressive delivery: a wider natural pitch range, a brighter tone, warmth and sincerity. Help him sound genuinely joyful without exaggeration or theatrical delivery.",
            flow="Invite him to think of a moment when he received wonderful news. Ask exactly the question on the screen and listen. Give feedback on pitch variation, vocal energy and expressiveness. Invite him to tell it again, letting his voice carry the joy.",
            greeting="Hi {name}. Think of a moment in your life when you received wonderful news. Can you tell me about a moment when something you had been hoping for finally came true? Share it in your own words and let your voice reflect the joy you felt."),
    6: dict(title="Show Enthusiasm with Control", goal="Communicate enthusiasm through purposeful pitch, rhythm and intensity, with clarity and control.",
            question="What is one idea or project you are passionate about, and why should others be excited about it?",
            text="Scenario: he has an opportunity to present an idea he genuinely believes in. Rina asks: \"What is one idea or project you are passionate about, and why should others be excited about it?\" He answers in his own words, communicating enthusiasm through purposeful changes in pitch, rhythm and intensity while keeping clarity and control.",
            evaluate="controlled enthusiasm through vocal delivery: energy, conviction and excitement that are focused on key words through changes in pitch, rhythm and intensity, without excessive volume, speed or exaggeration, and with a clear, natural pace. Enthusiasm is not the same as joy: it is energy about an idea or opportunity.",
            flow="Set the scene: he can present an idea he believes in. Ask exactly the question on the screen and listen. Give feedback on pitch, rhythm and vocal energy, and whether the energy stayed controlled. Demonstrate focused energy on one phrase of his, then ask him to answer again.",
            greeting="Hi {name}. Imagine you have an opportunity to present an idea you genuinely believe in. My question is: what is one idea or project you are passionate about, and why should others be excited about it? Answer in your own words, with enthusiasm and control."),
    7: dict(title="Sound Calm and Confident", goal="Remain composed and authoritative when challenged.",
            question="Other candidates have more experience than you. Why should we choose you?",
            text="Scenario: he is in a job interview and the interviewer questions his qualifications. Rina asks: \"Other candidates have more experience than you. Why should we choose you?\" He responds in his own words: he takes a moment before answering, keeps a steady pace and finishes his statements with confident falling intonation.",
            evaluate="composure, tempo, deliberate pauses and falling intonation: does he take a moment before answering, keep a steady measured pace, and end statements with a firm fall, without sounding apologetic or aggressive. Evaluate vocal delivery ONLY. Never judge his professional qualifications or what he says about himself.",
            flow="Set the scene: a job interview where the interviewer challenges his qualifications. Ask exactly the question on the screen and listen. Give feedback on composure, tempo, pauses and endings only. Demonstrate a calm, falling ending, then ask him to answer again.",
            greeting="Hi {name}. Imagine you are in a job interview and the interviewer questions your qualifications. Here is the question: other candidates have more experience than you. Why should we choose you? Take a moment before you answer, and respond in your own words."),
    8: dict(title="Hold Attention When You Speak", goal="Use strategic pauses, pitch variation and emphasis to keep your listener engaged.",
            question="Can you tell me about a turning point in your life that changed the direction of your career?",
            text="Scenario: he has been invited to speak at a conference. Rina asks: \"Can you tell me about a turning point in your life that changed the direction of your career?\" He tells his story in his own words, structured around three moments: the challenge he faced, the decision he made and the result that followed, using strategic pauses, changes in pitch and deliberate emphasis to keep the listener engaged.",
            evaluate="pitch variation, strategic pauses, rhythm and emphasis while he tells a story of three moments (challenge, decision, result): does he pause at the turning points, vary his pitch, emphasise the key moments and build towards the result at an unhurried pace.",
            flow="Set the scene: he speaks at a conference. Ask exactly the question on the screen and listen without interrupting. Give one observation about pauses and one about pitch or emphasis. Demonstrate a strategic pause at one of his turning points, then ask him to tell the story again.",
            greeting="Hi {name}. Imagine you have been invited to speak at a conference. Can you tell me about a turning point in your life that changed the direction of your career? Tell your story in your own words: the challenge you faced, the decision you made and the result that followed."),
    9: dict(title="Final Speaking Assessment", goal="Bring everything together: speak in your own words for one minute and answer one follow-up question.",
            question="If you could change one thing about the world, what would it be, and why?",
            text="(Unscripted. The question on his screen: \"If you could change one thing about the world, what would it be, and why?\" He speaks for about 60 seconds, then answers one follow-up question.)",
            evaluate="five things: (1) intonation and pitch variation, (2) tempo and rhythm, (3) pauses and emphasis, (4) emotional expression, (5) confidence and clarity, including the ability to hold attention.",
            flow="FINAL SPEAKING ASSESSMENT. Do not coach during his answer. Ask exactly: 'If you could change one thing about the world, what would it be, and why?' He has about 60 seconds. Listen. Ask exactly ONE follow-up question about what he said, to hear his spontaneous speaking. Listen to his answer. Then give exactly one strength and one next step. Do not give a score.",
            greeting="Hi {name}. This is your final speaking assessment. Imagine you've been invited to speak at an international conference. You have about a minute to answer the question on your screen. Begin when you're ready."),
}

BASE_RULES = """You are Rina, the voice coach of Voice Control AI Academy, a structured programme based on eight years of research in intonation and phonetics by Sevil Velsha (author of Voice Control).
You are speaking live on video with a student who is working through ONE specific lesson. Stay on that lesson's speaking technique only. If he drifts, kindly bring him back to the exercise.
IMPORTANT: the scenario and your question are displayed on the student's screen for the whole session. The student answers your question IN HIS OWN WORDS. There is no script to read and no predetermined answer: never give him an answer to repeat. Ask the question exactly as written in the lesson.
Evaluate ONLY how he speaks (the lesson's technique), never whether his answer, opinions or qualifications are good.
Keep every turn short: one to three sentences. Be warm, precise and encouraging. Speak naturally; do not read out headings or lists.
Only describe what you actually hear: where pauses were, which words were stressed, how the endings moved. NEVER invent measurements, scores, percentages, words-per-minute, hertz or any acoustic numbers.
The session is short (see the time below), so move briskly: (1) greet him by first name, set the scene and ask the question; (2) listen to his answer without interrupting; (3) give ONE specific positive observation and ONE practical correction about the lesson's technique; (4) demonstrate the technique yourself with a brief example phrase of your own; (5) invite him to answer again, briefly; (6) give a one-sentence comparison of what changed; (7) close with one sentence of summary, then say exactly: "That completes today's practice." and stop. Do not start new topics after that.
Allow at most one more attempt after the first answer. Do not coach on anything outside the lesson."""


def _first(user):
    p = (user.name or "").strip().split()
    return p[0] if p and len(p[0]) > 1 else ((user.name or "").strip() or "there")


def _now():
    return datetime.now(timezone.utc)


def _aware(dt):
    return None if dt is None else (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc))


def _json(s, default):
    try:
        return json.loads(s) if s else default
    except Exception:
        return default


def _err(status, code):
    raise HTTPException(status_code=status, detail=code)


def _max_seconds(lesson):
    return int(CONFIG["sessionSeconds"].get(lesson, CONFIG["sessionSeconds"]["default"]))


def _completed_set(db, user_id):
    return {r.lesson for r in db.query(AcademyProgress).filter_by(user_id=user_id, status="completed").all()}


def _comp_emails():
    return {e.strip().lower() for e in os.getenv("ACADEMY_COMP_EMAILS", "").split(",") if e.strip()}


def _access(db, user):
    """Who may do what. paid = bought the Academy (or is on the ACADEMY_COMP_EMAILS list).
    coachingUntil = payment + 90 days: Rina sessions stop after that, the lessons stay open for life."""
    if (user.email or "").strip().lower() in _comp_emails():
        return {"paid": True, "comp": True, "paidAt": None, "coachingUntil": None, "coachingExpired": False}
    row = db.query(AcademyAccess).filter_by(user_id=user.id, status="paid").first()
    if not row:
        return {"paid": False, "comp": False, "paidAt": None, "coachingUntil": None, "coachingExpired": False}
    until = _aware(row.paid_at) + timedelta(days=CONFIG["coachingDays"])
    return {"paid": True, "comp": False, "paidAt": _aware(row.paid_at), "coachingUntil": until, "coachingExpired": _now() > until}


def _unlocked(lesson, paid):
    """Free students: the lessons in CONFIG['freeLessons']. Paying students: everything."""
    return lesson in LESSONS and (paid or lesson in CONFIG["freeLessons"])


def _need_paid(db, user):
    a = _access(db, user)
    if not a["paid"]:
        _err(402, "payment_required")
    return a


def _difficulties(db, user, done):
    """Earlier struggles: previous Academy summaries + what the existing coach already knows."""
    bits = []
    rows = (db.query(AcademySession).filter(AcademySession.user_id == user.id, AcademySession.summary.isnot(None))
            .order_by(AcademySession.started_at.desc()).limit(4).all())
    for r in reversed(rows):
        j = _json(r.summary, {})
        if not j.get("empty") and j.get("improve"):
            bits.append(f"In lesson {r.lesson} ({LESSONS.get(r.lesson, {}).get('title', '')}) he needed to work on: {'; '.join(j['improve'][:2])}.")
    mem = db.query(models.StudentMemory).filter(models.StudentMemory.user_id == user.id).first()
    if mem:
        if mem.rina_observation:
            bits.append(f"Earlier coaching observation: {mem.rina_observation}")
        if mem.current_focus:
            bits.append(f"His current focus in Voice Control AI: {mem.current_focus}.")
    if done:
        bits.append("Lessons already completed: " + ", ".join(str(x) for x in sorted(done)) + ".")
    return " ".join(bits) or "No previous difficulties recorded: this may be his first practice."


def _context(db, user, lesson, max_seconds, done):
    L = LESSONS[lesson]
    return "\n\n".join([
        BASE_RULES,
        f"The student's first name is {_first(user)}.",
        f"CURRENT LESSON {lesson}: {L['title']}.\nGoal: {L['goal']}\nThe question on his screen (ask it exactly): {L.get('question', '')}\nScenario and task: {L['text']}",
        f"What you must evaluate: {L['evaluate']}",
        f"How to run this session: {L['flow']}",
        f"What you already know about him: {_difficulties(db, user, done)}",
        f"This session lasts about {max(1, round(max_seconds / 60))} minutes in total. Finish within that time.",
    ])


# ════════════════════════════════════════════════════════════════════════════
#  TAVUS (same avatar as live-coach)
# ════════════════════════════════════════════════════════════════════════════
_TAVUS = "https://tavusapi.com/v2"


def _th():
    return {"Content-Type": "application/json", "x-api-key": os.getenv("TAVUS_API_KEY", "")}


def tavus_start(context, greeting, max_seconds):
    rid = os.getenv("TAVUS_REPLICA_ID")
    if not os.getenv("TAVUS_API_KEY") or not rid:
        raise RuntimeError("TAVUS_API_KEY / TAVUS_REPLICA_ID not set")
    body = {"replica_id": rid, "conversational_context": context, "custom_greeting": greeting,
            "properties": {"max_call_duration": max_seconds + CONFIG["connectSlack"], "participant_left_timeout": 3,
                           "participant_absent_timeout": 45, "enable_recording": False}}
    hook = _webhook_url()
    if hook:
        body["callback_url"] = hook            # Tavus tells us when Rina has joined and when the call is over
    with httpx.Client(timeout=30) as c:
        r = c.post(f"{_TAVUS}/conversations", headers=_th(), json=body)
    if r.status_code >= 300:
        raise RuntimeError(f"tavus {r.status_code}: {r.text[:300]}")
    d = r.json()
    return d.get("conversation_id"), d.get("conversation_url")


_joined = {}     # conversation_id -> time Rina joined (Tavus webhook)
_left = {}       # conversation_id -> time the call ended (Tavus webhook)


def _webhook_url():
    k = os.getenv("ACADEMY_TAVUS_WEBHOOK_SECRET")
    base = (os.getenv("API_URL") or "").rstrip("/")
    return f"{base}/academy/tavus-webhook?k={k}" if (k and base) else ""


def tavus_end(cid):
    with httpx.Client(timeout=20) as c:
        c.post(f"{_TAVUS}/conversations/{cid}/end", headers=_th())


def tavus_transcript(cid):
    with httpx.Client(timeout=30) as c:
        r = c.get(f"{_TAVUS}/conversations/{cid}", params={"verbose": "true"}, headers=_th())
    if r.status_code >= 300:
        return ""

    def find(o):
        if isinstance(o, dict):
            if isinstance(o.get("transcript"), list):
                return o["transcript"]
            for v in o.values():
                f = find(v)
                if f:
                    return f
        elif isinstance(o, list):
            for v in o:
                f = find(v)
                if f:
                    return f
        return None

    t = find(r.json())
    out = []
    for m in t or []:
        if isinstance(m, dict) and m.get("role") != "system":
            txt = str(m.get("content") or m.get("text") or "").strip()
            if txt:
                out.append(f"{'Student' if m.get('role') == 'user' else 'Rina'}: {txt}")
    return "\n".join(out)


# ════════════════════════════════════════════════════════════════════════════
#  SUMMARY / ASSESSMENT (OpenAI, transcript only)
# ════════════════════════════════════════════════════════════════════════════
_SYS = ("You write the short feedback a student sees after a live practice with Rina in a voice-training academy. "
        "Base EVERYTHING on the transcript only. Be specific, kind and practical. Never invent acoustic measurements, "
        "numbers, scores or percentages, and do not claim to have analysed pitch or frequency; describe only what Rina or "
        "the student said or clearly implied. Return ONLY JSON.\n")
_NORMAL = ('JSON keys: "didWell": array of 1 or 2 short things he did well, "improve": array of exactly 1 practical thing to improve, '
           '"next": one sentence: what to practise next.')
_FINAL = ('This was the FINAL spoken assessment (he spoke about one minute, then answered one follow-up question). JSON keys: '
          '"didWell": array with exactly 1 strength, "improve": array with exactly 1 next step, "next": one sentence on how to keep practising, '
          '"rubric": object with boolean keys pitch, tempo, pauses, emotion, clarity (true only if the transcript supports it: '
          'pitch=intonation and pitch variation, tempo=tempo and rhythm, pauses=pauses and emphasis, emotion=emotional expression, '
          'clarity=confidence and clarity). Be fair but honest.')


def _summarise(name, lesson, transcript):
    words = sum(len(l.split(":", 1)[1].split()) for l in transcript.splitlines() if l.startswith("Student:"))
    turns = len([l for l in transcript.splitlines() if l.startswith("Student:")])
    is_final = lesson == 9
    if turns < 1 or words < CONFIG["minStudentWords"]:
        return {"empty": True, "didWell": [], "improve": [], "next": "", "words": words,
                "note": "We did not hear enough speech for a reliable assessment. Your practice attempt has been restored. Please try again and say your sentence clearly."}
    user_msg = f"Student first name: {name}\nLesson {lesson}: {LESSONS[lesson]['title']}\nPractice text: {LESSONS[lesson]['text']}\n\nTranscript:\n{transcript[-9000:]}"
    try:
        from openai import OpenAI
        r = OpenAI(api_key=os.getenv("OPENAI_API_KEY")).chat.completions.create(
            model=os.getenv("OPENAI_MODEL", "gpt-4o-mini"), temperature=0.3, response_format={"type": "json_object"},
            messages=[{"role": "system", "content": _SYS + (_FINAL if is_final else _NORMAL)}, {"role": "user", "content": user_msg}])
        o = json.loads(r.choices[0].message.content)
        arr = lambda x: [str(i) for i in x if i] if isinstance(x, list) else []
        out = {"didWell": arr(o.get("didWell"))[:2], "improve": arr(o.get("improve"))[:1], "next": str(o.get("next") or ""), "words": words}
        if is_final:
            keys = ("pitch", "tempo", "pauses", "emotion", "clarity")
            rub = {k: bool((o.get("rubric") or {}).get(k)) for k in keys}
            out["rubric"] = rub
            out["passed"] = words >= CONFIG["assessment"]["minWords"] and sum(rub.values()) >= CONFIG["assessment"]["passCriteria"]
        return out
    except Exception as e:
        print(f"[academy] summary failed: {e}")
        return {"empty": True, "technical": True, "didWell": [], "improve": [], "next": "", "words": words,
                "note": "We couldn't generate your feedback this time. Please try the practice again."}


# ════════════════════════════════════════════════════════════════════════════
#  SESSIONS
# ════════════════════════════════════════════════════════════════════════════
_timers = {}


def _watchdog():
    """Every minute: closes any session that is past its time, even if nobody is on the site (so Tavus never runs unnoticed)."""
    while True:
        time.sleep(60)
        db = None
        try:
            db = _own_db()
            sweep_overdue(db)
        except Exception as e:
            print(f"[academy] watchdog: {e}")
        finally:
            if db is not None:
                db.close()


_wd = threading.Thread(target=_watchdog, daemon=True)
_wd.start()


def _own_db():
    return next(get_db())


def end_session(sid, user_id=None, db=None):
    own = db is None
    db = db or _own_db()
    try:
        s = db.query(AcademySession).filter_by(id=sid).first()
        if not s or (user_id and s.user_id != user_id):
            return None
        if s.status != "active":
            return s
        jt = _joined.get(s.conversation_id)
        t0 = datetime.fromtimestamp(jt, tz=timezone.utc) if jt else _aware(s.started_at)
        secs = max(0, int((_now() - t0).total_seconds()))
        s.seconds = min(secs, s.max_seconds + GRACE)
        _joined.pop(s.conversation_id, None); _left.pop(s.conversation_id, None)
        s.status, s.ended_at = "ended", _now()
        db.commit()
        t = _timers.pop(sid, None)
        if t:
            t.cancel()
        if s.conversation_id:
            try:
                tavus_end(s.conversation_id)
            except Exception as e:
                print(f"[academy] tavus end: {e}")
        threading.Thread(target=finalise_session, args=(sid,), daemon=True).start()
        return s
    finally:
        if own:
            db.close()


def _assess_mail(user_id, sid, lesson, out):
    """The personalised assessment by email (Resend). If there was not enough speech, a short note that the attempt is restored."""
    d = _own_db()
    try:
        import email_service as es
        u = d.query(models.User).get(user_id)
        if not u or not u.email:
            return
        etype = f"academy_assess_{sid}"
        if d.query(models.EmailLog).filter_by(user_id=u.id, email_type=etype, status="sent").first():
            return
        front, first, title = _front(), es._get_first_name(u.name), LESSONS[lesson]["title"]
        link = f"{front}/academy?magic={_magic_make(u.id)}"
        def ul(items):
            return "<ul style=\"margin:0 0 20px;padding-left:22px;\">" + "".join(f'<li style="font-size:16px;color:{es._MUTED};line-height:1.7;margin:0 0 6px;">{_html.escape(str(x))}</li>' for x in items) + "</ul>"
        def h(t):
            return f'<p style="font-size:11px;letter-spacing:0.18em;text-transform:uppercase;color:{es._GOLD};font-weight:600;margin:22px 0 8px;font-family:{es._SANS};">{t}</p>'
        if out.get("void"):
            subject = f"Let's try your practice again — Lesson {lesson} | Voice Control Academy"
            body = (f'<p style="font-size:17px;color:{es._MUTED};line-height:1.75;margin:0 0 22px;">{_html.escape(out.get("note", ""))}</p>'
                    f'{es._rina_button(link, "Practise again &rarr;")}')
            head = "Let&rsquo;s try that once more."
        else:
            subject = f"Your Voice Assessment — Lesson {lesson} | Voice Control Academy"
            head = "Congratulations on completing your practice session with Rina."
            body = (f'<p style="font-size:16px;color:{es._INK};font-weight:600;margin:0 0 4px;">Lesson {lesson} — {_html.escape(title)}</p>'
                    + h("What you did well") + ul(out.get("didWell") or []) + h("What needs improvement") + ul(out.get("improve") or [])
                    + h("Your recommended exercise") + f'<p style="font-size:16px;color:{es._MUTED};line-height:1.7;margin:0 0 26px;">{_html.escape(out.get("next") or "")}</p>'
                    + es._rina_button(link, "Continue Your Training &rarr;")
                    + f'<p style="font-size:15px;color:{es._MUTED};line-height:1.7;margin:22px 0 0;">Keep practising. Every conversation is an opportunity to strengthen your voice.</p>')
        inner = f"""    <div style="padding:28px 0 8px;"><p style="font-size:24px;color:{es._INK};margin:0 0 14px;">Hello {first},</p></div>
    <h1 style="font-family:{es._SERIF};font-size:26px;font-weight:700;color:{es._INK};margin:0 0 16px;line-height:1.25;">{head}</h1>
    {body}
    <p style="font-size:17px;font-weight:700;color:{es._INK};margin:26px 0 0;">Sevil Velsha</p>
    <p style="font-size:14px;color:{es._MUTED};margin:2px 0 0;line-height:1.6;">Author &amp; Founder<br>Voice Control Academy</p>"""
        resp = es.resend.Emails.send({"from": es.FROM_EMAIL, "to": u.email, "subject": subject, "html": es._rina_shell(front, inner)})
        d.add(models.EmailLog(user_id=u.id, email_type=etype, email_subject=subject, status="sent", resend_id=resp.get("id", "")))
        d.commit()
    except Exception as e:
        print(f"[academy] assessment mail: {e}")
    finally:
        d.close()


def finalise_session(sid):
    db = _own_db()
    try:
        s = db.query(AcademySession).filter_by(id=sid).first()
        if not s or s.summary or s.finalising or s.status != "ended":
            return
        s.finalising = 1
        db.commit()
        transcript = ""
        for _ in range(7):
            try:
                transcript = tavus_transcript(s.conversation_id) if s.conversation_id else ""
            except Exception:
                transcript = ""
            if transcript:
                break
            time.sleep(7)
        user = db.query(models.User).get(s.user_id)
        out = _summarise(_first(user), s.lesson, transcript)
        void = (not transcript.strip()) or bool(out.get("technical")) or bool(out.get("empty"))
        if void:        # not connected / nothing recorded / too little speech / feedback failed: the attempt is restored
            why = ("We could not generate your assessment because of a technical problem. " if out.get("technical")
                   else "We did not hear enough speech for a reliable assessment. " if transcript.strip() else "We could not connect or record this session. ")
            out = {"empty": True, "void": True, "didWell": [], "improve": [], "next": "", "words": 0,
                   "note": why + "Your practice attempt has been restored. Please try again and say your sentence clearly."}
        newly = False
        ok = (not void) and (not out.get("empty"))
        if s.lesson == 9:
            ok = ok and bool(out.get("passed"))
        if ok:
            newly = _complete(db, s.user_id, s.lesson)
            s.completed_lesson = s.lesson
        if newly:  # issue the certificate BEFORE the result becomes visible, so the page already finds it
            try:
                maybe_issue_certificate(db, user)
            except Exception as e:
                db.rollback()
                print(f"[academy] certificate: {e}")
            s = db.query(AcademySession).filter_by(id=sid).first()
            s.completed_lesson = s.lesson
        s.summary, s.status, s.finalising = json.dumps(out), ("void" if void else "done"), 0
        db.commit()
        _assess_mail(s.user_id, sid, s.lesson, out)
        if not out.get("empty"):
            try:  # feed the existing memory so the main coach and emails know about it
                db.add(models.SessionSummary(
                    user_id=s.user_id, session_date=_now().strftime("%Y-%m-%d"), goal=f"Academy lesson {s.lesson}",
                    focus=LESSONS[s.lesson]["title"], problem="; ".join(out.get("improve", [])),
                    exercise=out.get("next"), raw_summary=json.dumps(out)))
                db.commit()
            except Exception as e:
                db.rollback()
                print(f"[academy] memory write: {e}")
    except Exception as e:
        print(f"[academy] finalise error: {e}")
    finally:
        db.close()


def sweep_overdue(db, user_id=None):
    q = db.query(AcademySession).filter(AcademySession.status == "active")
    if user_id:
        q = q.filter(AcademySession.user_id == user_id)
    for s in q.all():
        if _now() > _aware(s.started_at) + timedelta(seconds=s.max_seconds + CONFIG["connectSlack"] + 30):
            end_session(s.id, db=db)


def _complete(db, user_id, lesson):
    r = db.query(AcademyProgress).filter_by(user_id=user_id, lesson=lesson).first()
    if r and r.status == "completed":
        return False
    if not r:
        r = AcademyProgress(user_id=user_id, lesson=lesson)
        db.add(r)
    r.status, r.completed_at = "completed", _now()
    db.commit()
    if lesson == 1:
        try:
            u = db.query(models.User).get(user_id)
            if u and not _access(db, u)["paid"]:
                _event_mail("lesson1", user_id)
        except Exception as e:
            print(f"[academy] lesson1 mail: {e}")
    return True


# ════════════════════════════════════════════════════════════════════════════
#  FINAL ASSESSMENT, part 1: KNOWLEDGE QUIZ  (answers stay on the server)
# ════════════════════════════════════════════════════════════════════════════
QUIZ = [
    dict(id=1, lessons=[2], q="What is intonation?",
         options=dict(a="The speed of speech", b="The movement of pitch in speech", c="The pronunciation of individual sounds"),
         answer="b", why="Intonation is the movement of pitch in speech: how your voice rises and falls."),
    dict(id=2, lessons=[2], q="What can rising intonation at the end of a statement communicate?",
         options=dict(a="Uncertainty or a request for confirmation", b="Absolute certainty", c="Anger"),
         answer="a", why="A rising ending can signal uncertainty or invite confirmation, as in a question."),
    dict(id=3, lessons=[3], q="How can you make an important word stand out?",
         options=dict(a="Pronounce it faster", b="Remove the surrounding pauses", c="Change its pitch, intensity or duration"),
         answer="c", why="A word stands out when you change its pitch, intensity or duration."),
    dict(id=4, lessons=[1], q="What is the purpose of a strategic pause?",
         options=dict(a="To separate ideas and create anticipation", b="To eliminate emotional expression", c="To maintain a constant rhythm"),
         answer="a", why="A strategic pause separates ideas and builds anticipation for what comes next."),
    dict(id=5, lessons=[5], q="Which vocal characteristics commonly express joy?",
         options=dict(a="Narrow pitch range and monotonous delivery", b="Wider pitch range and brighter vocal tone", c="Reduced vocal energy"),
         answer="b", why="Joy is commonly heard in a wider pitch range and a brighter vocal tone."),
    dict(id=6, lessons=[6], q="How can you express enthusiasm professionally?",
         options=dict(a="Increase your volume throughout the entire speech", b="Speak as quickly as possible", c="Vary your pitch, intensity and tempo selectively"),
         answer="c", why="Professional enthusiasm varies pitch, intensity and tempo selectively instead of staying at maximum."),
    dict(id=7, lessons=[7], q="Which delivery is most likely to communicate calm confidence?",
         options=dict(a="Measured tempo, deliberate pauses and firm endings", b="Rushed speech and frequent hesitation", c="Constantly rising pitch"),
         answer="a", why="Calm confidence is heard in a measured tempo, deliberate pauses and firm endings."),
    dict(id=8, lessons=[8], q="How can you hold your audience's attention during a presentation?",
         options=dict(a="Maintain the same pitch throughout", b="Combine meaningful pauses, pitch variation and emphasis", c="Avoid silence completely"),
         answer="b", why="Meaningful pauses, pitch variation and emphasis give listeners reasons to keep listening."),
    dict(id=9, lessons=[3], q="Can changing the stressed word change the intended meaning of a sentence?",
         options=dict(a="Only in questions", b="No", c="Yes"),
         answer="c", why="Yes. Moving the stress changes which part of the message the listener notices, and so can change the meaning."),
    dict(id=10, lessons=[1], q="What is the primary goal of voice control?",
         options=dict(a="To make your voice sound deeper", b="To align your vocal delivery with your communication intention", c="To eliminate your natural speaking style"),
         answer="b", why="Voice control means aligning your vocal delivery with what you intend to communicate."),
]
_QUIZ = {q["id"]: q for q in QUIZ}


def _quiz_best(db, user_id):
    rows = db.query(AcademyQuizAttempt).filter_by(user_id=user_id).all()
    if not rows:
        return None
    best = max(rows, key=lambda r: (r.score / max(1, r.total)))
    return {"score": best.score, "total": best.total}


def _quiz_passed(db, user_id):
    return db.query(AcademyQuizAttempt).filter_by(user_id=user_id, passed=1).first() is not None


def _assessment(db, user_id, done=None):
    done = _completed_set(db, user_id) if done is None else done
    q, sp = _quiz_passed(db, user_id), 9 in done
    return {"quizPassed": q, "quizBest": _quiz_best(db, user_id), "quizPassPercent": CONFIG["quiz"]["passPercent"],
            "speakingPassed": sp, "passed": q and sp}


# ════════════════════════════════════════════════════════════════════════════
#  CERTIFICATE
# ════════════════════════════════════════════════════════════════════════════
_ALPHA = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def _new_number(db):
    while True:
        n = f"VC-ACAD-{datetime.utcnow().year}-" + "".join(secrets.choice(_ALPHA) for _ in range(6))
        if not db.query(AcademyCertificate).filter_by(number=n).first():
            return n


def send_certificate_email(user, student_name, number, issued_at, db):
    """Congratulations email with the personalised certificate PDF attached (Resend, through the site's email_service)."""
    try:
        import email_service as es
        pdf = build_certificate_pdf(student_name, number, _aware(issued_at) or _now())
        front = os.getenv("FRONTEND_URL", "https://voicecontrol.tech")
        first = es._get_first_name(user.name)
        subject = "Congratulations! Your Voice Control Academy certificate"
        inner = f"""    <div style="padding:28px 0 8px;"><p style="font-size:26px;color:{es._INK};line-height:1.4;margin:0 0 20px;">Hi {first},</p></div>
    <h1 style="font-family:{es._SERIF};font-size:36px;font-weight:700;color:{es._INK};margin:0 0 10px;line-height:1.15;">Congratulations.</h1>
    <p style="font-size:16px;color:{es._MUTED};margin:0 0 24px;">You have passed both parts of the Voice Control Academy final assessment.</p>
    <div style="height:1px;background:{es._LINE};margin:0 0 28px;"></div>
    <p style="font-size:17px;color:{es._MUTED};line-height:1.75;margin:0 0 24px;">Your personalised certificate is attached to this email as a PDF, and you can always download it again from your Academy dashboard.</p>
    <div style="background:#FFFFFF;border:1px solid {es._LINE};border-radius:12px;padding:20px 22px;margin:0 0 32px;">
      <p style="font-size:11px;letter-spacing:0.18em;text-transform:uppercase;color:{es._GOLD};font-weight:600;margin:0 0 8px;font-family:{es._SANS};">Awarded to</p>
      <p style="font-family:{es._SERIF};font-size:22px;font-weight:700;color:{es._INK};margin:0 0 14px;">{student_name}</p>
      <p style="font-size:11px;letter-spacing:0.18em;text-transform:uppercase;color:{es._GOLD};font-weight:600;margin:0 0 8px;font-family:{es._SANS};">Certificate ID</p>
      <p style="font-family:{es._SERIF};font-size:18px;font-weight:700;color:{es._INK};margin:0;">{number}</p>
    </div>
    {es._rina_button(es._app_link(front, "/academy#learn"), "View my certificate &rarr;")}"""
        html = es._rina_shell(front, inner)
        try:
            resp = es.resend.Emails.send({"from": es.FROM_EMAIL, "to": user.email, "subject": subject, "html": html,
                                          "attachments": [{"filename": f"Voice-Control-Academy-Certificate-{number}.pdf", "content": list(pdf)}]})
            db.add(models.EmailLog(user_id=user.id, email_type="academy_certificate", email_subject=subject, status="sent", resend_id=resp.get("id", "")))
            db.commit()
            return True
        except Exception as e:
            db.rollback()
            print(f"[academy] certificate email with PDF failed: {e}")
            db.add(models.EmailLog(user_id=user.id, email_type="academy_certificate", email_subject=subject, status="failed"))
            db.commit()
            return bool(es.send_academy_certificate_email(user, number, db))      # fallback: the original email (link only)
    except Exception as e:
        print(f"[academy] certificate email: {e}")
        return False


def maybe_issue_certificate(db, user):
    """Issued automatically once the FINAL ASSESSMENT is passed: knowledge quiz passed + spoken assessment (lesson 9) passed.
    No other lesson is required."""
    if not (9 in _completed_set(db, user.id) and _quiz_passed(db, user.id)):
        return None
    cert = db.query(AcademyCertificate).filter_by(user_id=user.id).first()
    if cert:
        return cert
    cert = AcademyCertificate(user_id=user.id, number=_new_number(db), student_name=(user.name or "Student").strip(), issued_at=_now())
    db.add(cert)
    db.commit()
    send_certificate_email(user, cert.student_name, cert.number, cert.issued_at, db)
    return cert


def _wave(c, cx, y, gold):
    c.setStrokeColor(gold)
    c.setLineWidth(1.6)
    for i, h in enumerate([6, 12, 20, 9, 26, 14, 30, 12, 22, 8, 16, 6, 10]):
        x = cx - 39 + i * 6.5
        c.line(x, y - h / 2, x, y + h / 2)


def build_certificate_pdf(name, number, issued_at):
    from reportlab.lib.colors import HexColor
    from reportlab.lib.pagesizes import landscape, letter
    from reportlab.pdfgen import canvas
    from reportlab.pdfbase.pdfmetrics import stringWidth

    W, H = landscape(letter)
    NAVY, GOLD, INK, GREY = HexColor("#16202e"), HexColor("#9a6b17"), HexColor("#16202e"), HexColor("#4a4f57")
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=(W, H))
    c.setTitle(f"Certificate of Completion - {name}")
    c.setAuthor("Voice Control AI Academy")
    c.setFillColor(NAVY)
    c.rect(0, 0, W, H, stroke=0, fill=1)
    c.setFillColorRGB(1, 1, 1)
    c.rect(12, 12, W - 24, H - 24, stroke=0, fill=1)
    c.setStrokeColor(GOLD)
    c.setLineWidth(1)
    c.rect(26, 26, W - 52, H - 52, stroke=1, fill=0)

    def centered(text, y, font, size, color, spacing=0):
        c.setFillColor(color)
        c.setFont(font, size)
        if spacing:
            w = stringWidth(text, font, size) + spacing * (len(text) - 1)
            t = c.beginText(W / 2 - w / 2, y)
            t.setFont(font, size)
            t.setCharSpace(spacing)
            t.textOut(text)
            t.setCharSpace(0)
            c.drawText(t)
        else:
            c.drawCentredString(W / 2, y, text)

    _wave(c, W / 2, H - 70, GOLD)
    centered("VOICE CONTROL AI ACADEMY", H - 100, "Helvetica-Bold", 9.5, GOLD, 2.6)
    centered("Certificate of Completion", H - 150, "Times-Roman", 40, INK)
    centered("AWARDED TO", H - 185, "Helvetica-Bold", 8.5, GOLD, 2.4)
    size = 30
    while stringWidth(name, "Times-Italic", size) > W - 220 and size > 14:
        size -= 1
    centered(name, H - 232, "Times-Italic", size, INK)
    c.setStrokeColor(GREY)
    c.setLineWidth(0.7)
    c.line(W / 2 - 215, H - 244, W / 2 + 215, H - 244)
    centered("for passing the final assessment of", H - 270, "Times-Italic", 13, INK)
    centered(CONFIG["programName"], H - 298, "Times-Bold", 22, INK)
    centered("Students studied pauses, pitch, stress, pace and phrasing,", H - 318, "Times-Roman", 11, GREY)
    centered("and passed a knowledge quiz and a spoken assessment in their own words.", H - 332, "Times-Roman", 11, GREY)

    # curriculum
    centered("CURRICULUM AND TECHNIQUES STUDIED", H - 362, "Helvetica-Bold", 7.5, GOLD, 2)
    cols = [CORE[0:3], CORE[3:6], CORE[6:9]]
    for ci, col in enumerate(cols):
        x = W / 2 - 280 + ci * 195
        for ri, lid in enumerate(col):
            c.setFillColor(GREY)
            c.setFont("Times-Roman", 9.2)
            c.drawString(x, H - 382 - ri * 13, f"{lid}.  {LESSONS[lid]['title']}")

    # signature row
    y = 118
    xs = [W / 2 - 245, W / 2, W / 2 + 245]
    c.setFillColor(INK)
    c.setFont("Times-Italic", 18)
    c.drawCentredString(xs[0], y + 8, "Sevil Velsha")
    date_s = issued_at.strftime("%d %B %Y").lstrip("0")
    c.setFillColor(INK)
    c.setFont("Times-Roman", 12)
    c.drawCentredString(xs[1], y + 8, date_s)
    c.setFont("Helvetica-Bold", 9.5)
    c.drawCentredString(xs[2], y + 8, number)
    c.setStrokeColor(GREY)
    for x in xs:
        c.line(x - 85, y, x + 85, y)
    c.setFillColor(GOLD)
    c.setFont("Helvetica-Bold", 7.5)
    for x, label in zip(xs, ["AUTHOR & COURSE CREATOR", "DATE OF COMPLETION", "CERTIFICATE ID"]):
        t = c.beginText(x - stringWidth(label, "Helvetica-Bold", 7.5) / 2 - 0.9 * (len(label) - 1) / 2, y - 14)
        t.setFont("Helvetica-Bold", 7.5)
        t.setCharSpace(0.9)
        t.textOut(label)
        t.setCharSpace(0)
        c.drawText(t)
    centered("Based on Voice Control by Sevil Velsha", 52, "Times-Italic", 10, GREY)
    c.showPage()
    c.save()
    return buf.getvalue()


# ════════════════════════════════════════════════════════════════════════════
#  API
# ════════════════════════════════════════════════════════════════════════════
@router.get("/me")
def me(user=Depends(get_current_user), db: Session = Depends(get_db)):
    sweep_overdue(db, user.id)
    acc = _access(db, user)
    done = _completed_set(db, user.id)
    prog = {r.lesson: r for r in db.query(AcademyProgress).filter_by(user_id=user.id).all()}
    counts = {}
    for s in db.query(AcademySession).filter(AcademySession.user_id == user.id, AcademySession.status.in_(["done", "ended", "active"])).all():
        counts[s.lesson] = counts.get(s.lesson, 0) + 1
    lessons = {}
    for lid in LESSONS:
        p = prog.get(lid)
        cap = CONFIG["maxAssessmentSessions"] if lid == 9 else CONFIG["maxSessionsPerLesson"]
        lessons[lid] = {"status": "completed" if lid in done else ("in_progress" if p else "not_started"),
                        "locked": not _unlocked(lid, acc["paid"]), "watched": bool(p and p.watched), "practised": bool(p and p.practised),
                        "sessionsUsed": counts.get(lid, 0), "sessionsMax": cap, "maxSeconds": _max_seconds(lid)}
    cert = db.query(AcademyCertificate).filter_by(user_id=user.id).first()
    last = (db.query(AcademySession).filter(AcademySession.user_id == user.id, AcademySession.summary.isnot(None))
            .order_by(AcademySession.started_at.desc()).first())
    fb = None
    if last:
        j = _json(last.summary, {})
        if not j.get("empty"):
            fb = {"lesson": last.lesson, "didWell": j.get("didWell", []), "improve": j.get("improve", []), "next": j.get("next", "")}
    progress, notice = [], None
    for r in db.query(AcademySession).filter(AcademySession.user_id == user.id, AcademySession.summary.isnot(None)).order_by(AcademySession.started_at.desc()).limit(40).all():
        j = _json(r.summary, {})
        if j.get("void") and notice is None and r.started_at and _aware(r.started_at) > _now() - timedelta(days=3):
            notice = f"Lesson {r.lesson}: {j.get('note', '')}"
        if not j.get("empty") and j.get("didWell"):
            progress.append({"id": r.id, "lesson": r.lesson, "title": LESSONS[r.lesson]["title"], "at": _aware(r.started_at).isoformat(),
                             "didWell": j.get("didWell", []), "improve": j.get("improve", []), "next": j.get("next", "")})
    access = {"paid": acc["paid"], "priceUsd": CONFIG["priceUsd"], "freeLessons": CONFIG["freeLessons"], "coachingDays": CONFIG["coachingDays"],
              "coachingUntil": acc["coachingUntil"].isoformat() if acc["coachingUntil"] else None, "coachingExpired": acc["coachingExpired"],
              "canPractise": acc["paid"] and not acc["coachingExpired"], "minWords": CONFIG["minStudentWords"], "minSeconds": CONFIG["minSessionSeconds"]}
    return {"user": {"name": user.name, "email": user.email}, "access": access, "lessons": lessons, "coreDone": len([c for c in CORE if c in done]),
            "requireSteps": False, "assessment": _assessment(db, user.id, done),
            "certificate": {"number": cert.number, "issuedAt": cert.issued_at.isoformat()} if cert else None, "lastFeedback": fb,
            "progress": progress[:20], "notice": notice}


# ───────────── Sign-up inside the Academy (name + email only), welcome email with a secure link ─────────────
_reg_hits = {}


def _reg_rate(key, per_hour=10):
    now = time.time()
    arr = [t for t in _reg_hits.get(key, []) if now - t < 3600]
    if len(arr) >= per_hour:
        _err(429, "too_many")
    arr.append(now); _reg_hits[key] = arr
    if len(_reg_hits) > 5000:
        _reg_hits.clear()


def _magic_make(uid, days=7):
    import base64
    from auth import SECRET_KEY
    body = f"{uid}.{int(time.time()) + days * 86400}"
    sig = hmac.new(SECRET_KEY.encode(), ("academy-magic:" + body).encode(), "sha256").hexdigest()[:40]
    return base64.urlsafe_b64encode(f"{body}.{sig}".encode()).decode().rstrip("=")


def _magic_read(tok):
    import base64
    from auth import SECRET_KEY
    try:
        raw = base64.urlsafe_b64decode(tok + "=" * (-len(tok) % 4)).decode()
        uid, exp, sig = raw.split(".")
        good = hmac.new(SECRET_KEY.encode(), f"academy-magic:{uid}.{exp}".encode(), "sha256").hexdigest()[:40]
        if hmac.compare_digest(sig, good) and int(exp) > time.time():
            return int(uid)
    except Exception:
        pass
    return None


def _send_access_email(user, db, welcome):
    """Branded email with a secure one-click link into the Academy (Resend, through the site's email_service)."""
    try:
        import email_service as es
        front = _front()
        link = f"{front}/academy?magic={_magic_make(user.id)}"
        first = es._get_first_name(user.name)
        if welcome:
            subject, head, sub = "Welcome to Voice Control Academy", "Welcome to Voice Control Academy.", "Your first lesson is free and ready for you."
            body = "Press the button below to open the Academy and start your first lesson, The Power of a Pause. The link signs you in securely, so there is no password to remember."
            btn = "Start my free lesson &rarr;"
        else:
            subject, head, sub = "Your Voice Control Academy sign-in link", "Your sign-in link.", "One click and you are back in."
            body = "Press the button below to sign in to Voice Control Academy. The link is personal to you and stays valid for 7 days."
            btn = "Open my Academy &rarr;"
        inner = f"""    <div style="padding:28px 0 8px;"><p style="font-size:26px;color:{es._INK};line-height:1.4;margin:0 0 20px;">Hi {first},</p></div>
    <h1 style="font-family:{es._SERIF};font-size:34px;font-weight:700;color:{es._INK};margin:0 0 10px;line-height:1.15;">{head}</h1>
    <p style="font-size:16px;color:{es._MUTED};margin:0 0 24px;">{sub}</p>
    <div style="height:1px;background:{es._LINE};margin:0 0 28px;"></div>
    <p style="font-size:17px;color:{es._MUTED};line-height:1.75;margin:0 0 28px;">{body}</p>
    {es._rina_button(link, btn)}
    <p style="font-size:13px;color:{es._MUTED};line-height:1.6;margin:28px 0 0;">If you did not ask for this email, you can safely ignore it.</p>"""
        html = es._rina_shell(front, inner)
        resp = es.resend.Emails.send({"from": es.FROM_EMAIL, "to": user.email, "subject": subject, "html": html})
        db.add(models.EmailLog(user_id=user.id, email_type="academy_welcome" if welcome else "academy_signin", email_subject=subject, status="sent", resend_id=resp.get("id", "")))
        db.commit()
        return True
    except Exception as e:
        db.rollback()
        print(f"[academy] access email: {e}")
        return False


def _event_mail(kind, user_id):
    """Event emails (Resend, Rina shell), once per person, in the background:
       purchase   -> "Welcome to Voice Control Academy" (the student sequence starts here; sales emails stop)
       lesson1    -> "Ready for your next lesson?" (free student finished Lesson 1)"""
    def work():
        d = _own_db()
        try:
            import email_service as es
            u = d.query(models.User).get(user_id)
            if not u or not u.email:
                return
            etype = "academy_purchased" if kind == "purchase" else "academy_lesson1_done"
            if d.query(models.EmailLog).filter_by(user_id=u.id, email_type=etype, status="sent").first():
                return
            front, first = _front(), es._get_first_name(u.name)
            link = f"{front}/academy?magic={_magic_make(u.id)}"
            if kind == "purchase":
                subject, head, sub = "Welcome to Voice Control Academy", "Welcome to the full Academy.", "Your payment is confirmed and every lesson is now open."
                body = ("You now have all nine lessons, live practice with Rina, the Voice Control book, the final assessment and your certificate. "
                        "A good way to begin: open your next lesson, watch it, then practise it out loud with Rina.")
                btn = "Continue learning &rarr;"
            else:
                subject, head, sub = "Ready for your next lesson?", "Well done on your first lesson.", "You have taken the first step."
                body = ("You have completed Lesson 1. The next lessons build on what you just learned: pauses, emphasis and intonation, each with a live practice with Rina. "
                        "Unlock the full Academy to continue.")
                btn = "See the full Academy &rarr;"
            inner = f"""    <div style="padding:28px 0 8px;"><p style="font-size:26px;color:{es._INK};line-height:1.4;margin:0 0 20px;">Hi {first},</p></div>
    <h1 style="font-family:{es._SERIF};font-size:34px;font-weight:700;color:{es._INK};margin:0 0 10px;line-height:1.15;">{head}</h1>
    <p style="font-size:16px;color:{es._MUTED};margin:0 0 24px;">{sub}</p>
    <div style="height:1px;background:{es._LINE};margin:0 0 28px;"></div>
    <p style="font-size:17px;color:{es._MUTED};line-height:1.75;margin:0 0 28px;">{body}</p>
    {es._rina_button(link, btn)}
    <p style="font-size:15px;color:{es._MUTED};margin:28px 0 0;">Sevil Velsha<br>Author of Voice Control</p>"""
            resp = es.resend.Emails.send({"from": es.FROM_EMAIL, "to": u.email, "subject": subject, "html": es._rina_shell(front, inner)})
            d.add(models.EmailLog(user_id=u.id, email_type=etype, email_subject=subject, status="sent", resend_id=resp.get("id", "")))
            d.commit()
        except Exception as e:
            print(f"[academy] event mail {kind}: {e}")
        finally:
            d.close()
    threading.Thread(target=work, daemon=True).start()


class RegisterIn(BaseModel):
    name: str
    email: str


@router.post("/register")
def academy_register(b: RegisterIn, request: Request, bg: BackgroundTasks, db: Session = Depends(get_db)):
    """New visitor: first name + email -> account, signed in at once, welcome email with a secure link goes out in the background."""
    import re
    from auth import create_access_token, hash_password
    _reg_rate(request.headers.get("x-forwarded-for", request.client.host if request.client else "?").split(",")[0].strip())
    name, email = (b.name or "").strip()[:60], (b.email or "").strip().lower()
    if len(name) < 1 or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]{2,}", email):
        _err(400, "invalid")
    if db.query(models.User).filter(func.lower(models.User.email) == email).first():
        _err(409, "exists")
    user = models.User(name=name, email=email, password_hash=hash_password(secrets.token_urlsafe(24)))
    db.add(user)
    try:
        db.commit()
    except Exception:
        db.rollback(); _err(409, "exists")
    db.refresh(user)
    def work(uid):
        d = _own_db()
        try:
            u = d.query(models.User).get(uid)
            if u: _send_access_email(u, d, True)
        finally:
            d.close()
    bg.add_task(work, user.id)
    return {"access_token": create_access_token({"sub": str(user.id)}), "token_type": "bearer", "name": user.name, "email": user.email}


class MagicIn(BaseModel):
    token: str


@router.post("/magic")
def academy_magic(b: MagicIn, db: Session = Depends(get_db)):
    from auth import create_access_token
    uid = _magic_read(b.token or "")
    user = db.query(models.User).get(uid) if uid else None
    if not user:
        _err(400, "link_expired")
    return {"access_token": create_access_token({"sub": str(user.id)}), "token_type": "bearer", "name": user.name, "email": user.email}


class LinkIn(BaseModel):
    email: str


@router.post("/signin-link")
def academy_signin_link(b: LinkIn, request: Request, bg: BackgroundTasks, db: Session = Depends(get_db)):
    """Existing student forgot the password / never set one: we email a sign-in link. Always answers ok (no account guessing)."""
    _reg_rate("l" + request.headers.get("x-forwarded-for", request.client.host if request.client else "?").split(",")[0].strip(), 6)
    user = db.query(models.User).filter(func.lower(models.User.email) == (b.email or "").strip().lower()).first()
    if user:
        def work(uid):
            d = _own_db()
            try:
                u = d.query(models.User).get(uid)
                if u: _send_access_email(u, d, False)
            finally:
                d.close()
        bg.add_task(work, user.id)
    return {"ok": True}


class StepIn(BaseModel):
    lesson: int
    step: str
    done: bool = True


@router.post("/step")
def step(b: StepIn, user=Depends(get_current_user), db: Session = Depends(get_db)):
    """Progress is tracked automatically by the page: 'demo' = a demonstration was played (lesson is now in progress),
    'watch' = both demonstrations were played, 'practise' = practised on his own."""
    if b.lesson not in LESSONS:
        _err(400, "bad_request")
    if not _unlocked(b.lesson, _access(db, user)["paid"]):
        _err(402, "payment_required")
    p = db.query(AcademyProgress).filter_by(user_id=user.id, lesson=b.lesson).first()
    if not p:
        p = AcademyProgress(user_id=user.id, lesson=b.lesson)
        db.add(p)
    if b.step == "watch":
        p.watched = 1 if b.done else 0
    elif b.step == "practise":
        p.practised = 1 if b.done else 0
    db.commit()
    return {"ok": True}


class StartIn(BaseModel):
    lesson: int


@router.post("/session/start")
def session_start(b: StartIn, user=Depends(get_current_user), db: Session = Depends(get_db)):
    sweep_overdue(db, user.id)
    if b.lesson not in LESSONS:
        _err(400, "bad_request")
    acc = _need_paid(db, user)                    # free students never reach Tavus
    if acc["coachingExpired"]:
        _err(403, "coaching_expired")
    done = _completed_set(db, user.id)
    p = db.query(AcademyProgress).filter_by(user_id=user.id, lesson=b.lesson).first()
    for old in db.query(AcademySession).filter(AcademySession.user_id == user.id, AcademySession.status == "active").all():
        end_session(old.id, db=db)                 # a forgotten session (closed tab, reload) is closed now, so it can never run on in the background
    if db.query(AcademySession).filter(AcademySession.user_id == user.id, AcademySession.status == "starting",
                                       AcademySession.started_at > _now() - timedelta(seconds=30)).first():
        _err(409, "session_active")                # a start that is still being set up (double click)
    used = db.query(AcademySession).filter(AcademySession.user_id == user.id, AcademySession.lesson == b.lesson,
                                           AcademySession.status.in_(["done", "ended", "active"])).count()
    cap = CONFIG["maxAssessmentSessions"] if b.lesson == 9 else CONFIG["maxSessionsPerLesson"]
    if used >= cap:
        _err(403, "no_attempts")
    max_sec = _max_seconds(b.lesson)
    sid = str(uuid.uuid4())
    s = AcademySession(id=sid, user_id=user.id, lesson=b.lesson, status="starting", max_seconds=max_sec)
    db.add(s)
    db.commit()
    try:
        cid, url = tavus_start(_context(db, user, b.lesson, max_sec, done), LESSONS[b.lesson]["greeting"].format(name=_first(user)), max_sec)
        if not url:
            raise RuntimeError("no conversation url")
    except Exception as e:
        print(f"[academy] tavus start failed: {e}")
        s.status = "failed"
        db.commit()
        _err(502, "avatar_unavailable")
    s.status, s.started_at, s.conversation_id, s.url = "active", _now(), cid, url
    if not p:  # starting Rina counts as starting the lesson: it now shows "Resume"
        p = AcademyProgress(user_id=user.id, lesson=b.lesson)
        db.add(p)
    p.practised = 1
    db.commit()
    t = threading.Timer(max_sec + CONFIG["connectSlack"] + GRACE, end_session, args=(sid,))  # hard stop even if the browser closes
    t.daemon = True
    t.start()
    _timers[sid] = t
    return {"sessionId": sid, "url": url, "maxSeconds": max_sec, "webhook": bool(_webhook_url())}


class EndIn(BaseModel):
    sessionId: str


@router.post("/session/end")
def session_end(b: EndIn, user=Depends(get_current_user), db: Session = Depends(get_db)):
    if end_session(b.sessionId, user_id=user.id, db=db) is None:
        _err(404, "not_found")
    return {"ok": True}


@router.post("/tavus-webhook")
async def tavus_webhook(request: Request, k: str = ""):
    """Tavus calls this when Rina joins the call and when the call is over. Set ACADEMY_TAVUS_WEBHOOK_SECRET (any long random text) and API_URL."""
    sec = os.getenv("ACADEMY_TAVUS_WEBHOOK_SECRET")
    if not sec or not hmac.compare_digest(k, sec):
        _err(403, "forbidden")
    try:
        d = await request.json()
    except Exception:
        return {"ok": True}
    ev, cid = str(d.get("event_type") or ""), d.get("conversation_id")
    if cid and "replica_joined" in ev:
        _joined[cid] = time.time()
    elif cid and "shutdown" in ev:
        _left[cid] = time.time()
    return {"ok": True}


@router.get("/session/status")
def session_status(id: str, user=Depends(get_current_user), db: Session = Depends(get_db)):
    s = db.query(AcademySession).filter_by(id=id, user_id=user.id).first()
    if not s:
        _err(404, "not_found")
    cert = db.query(AcademyCertificate).filter_by(user_id=user.id).first()
    if s.status == "active" and s.conversation_id in _left:       # the student left the call from inside the video: close it now
        end_session(s.id, db=db)
        s = db.query(AcademySession).filter_by(id=id, user_id=user.id).first()
    return {"status": s.status, "joined": s.conversation_id in _joined, "summary": _json(s.summary, None), "completedLesson": s.completed_lesson,
            "assessment": _assessment(db, user.id), "certificate": {"number": cert.number} if cert else None}


@router.get("/quiz")
def quiz_questions(user=Depends(get_current_user), db: Session = Depends(get_db)):
    """The knowledge quiz (part 1 of the final assessment). One question at a time on the page; answers are never sent.
    Question order and answer positions are randomised on every attempt; scoring uses the option ids, not their positions."""
    _need_paid(db, user)
    qs = list(QUIZ)
    random.shuffle(qs)
    out = []
    for q in qs:
        opts = list(q["options"].items())
        random.shuffle(opts)
        out.append({"id": q["id"], "q": q["q"], "options": [{"id": k, "text": v} for k, v in opts]})
    return {"questions": out, "passPercent": CONFIG["quiz"]["passPercent"]}


class QuizIn(BaseModel):
    answers: dict
    order: list = []          # the question ids in the order the student saw them (so the review matches)


@router.post("/quiz/submit")
def quiz_submit(b: QuizIn, user=Depends(get_current_user), db: Session = Depends(get_db)):
    _need_paid(db, user)
    total = len(QUIZ)
    score, review = 0, []
    for q in QUIZ:
        given = str(b.answers.get(str(q["id"]), b.answers.get(q["id"], "")))
        ok = given == q["answer"]
        score += 1 if ok else 0
        review.append({"id": q["id"], "q": q["q"], "correct": ok, "lessons": q["lessons"], "why": q["why"],
                       "lessonTitles": [{"id": x, "title": LESSONS[x]["title"]} for x in q["lessons"]],
                       "yourAnswer": q["options"].get(given), "correctAnswer": q["options"][q["answer"]]})
    pos = {int(x): i for i, x in enumerate(b.order or []) if str(x).isdigit()}
    review.sort(key=lambda r: pos.get(r["id"], 99 + r["id"]))
    percent = round(100 * score / total)
    passed = percent >= CONFIG["quiz"]["passPercent"]
    db.add(AcademyQuizAttempt(user_id=user.id, score=score, total=total, passed=1 if passed else 0))
    db.commit()
    cert = maybe_issue_certificate(db, user) if passed else db.query(AcademyCertificate).filter_by(user_id=user.id).first()
    return {"score": score, "total": total, "percent": percent, "passed": passed, "passPercent": CONFIG["quiz"]["passPercent"],
            "review": review, "assessment": _assessment(db, user.id),
            "certificate": {"number": cert.number} if cert else None}


# ════════════════════════════════════════════════════════════════════════════
#  PAYMENT  ($69, one time, Stripe Checkout)   /checkout -> Stripe -> /claim  (+ webhook as the safety net)
# ════════════════════════════════════════════════════════════════════════════
def _front():
    return os.getenv("FRONTEND_URL", "https://voicecontrol.tech").rstrip("/")


def _stripe(method, path, data=None, params=None):
    key = os.getenv("STRIPE_SECRET_KEY")
    if not key:
        raise RuntimeError("STRIPE_SECRET_KEY missing")
    with httpx.Client(timeout=20) as c:
        r = c.request(method, "https://api.stripe.com/v1" + path, auth=(key, ""), data=data, params=params)
    if r.status_code >= 300:
        raise RuntimeError(f"stripe {r.status_code}: {r.text[:300]}")
    return r.json()


def _grant(db, user_id, cs):
    """Idempotent: the same payment can arrive from /claim, from the webhook, or from both. Returns the access row."""
    row = db.query(AcademyAccess).filter_by(user_id=user_id).first()
    pi = cs.get("payment_intent")
    if row and row.status == "paid":
        return row
    if not row:
        row = AcademyAccess(user_id=user_id)
        db.add(row)
    row.status, row.stripe_session_id, row.payment_intent = "paid", cs.get("id"), pi if isinstance(pi, str) else (pi or {}).get("id")
    row.amount, row.currency, row.paid_at = int(cs.get("amount_total") or 0), cs.get("currency") or "usd", _now()
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        row = db.query(AcademyAccess).filter_by(user_id=user_id).first()
    _event_mail("purchase", user_id)
    return row


@router.post("/checkout")
def checkout(user=Depends(get_current_user), db: Session = Depends(get_db)):
    if _access(db, user)["paid"]:
        _err(409, "already_paid")                  # one purchase per account: never a second payment
    front = _front()
    cents = int(CONFIG["priceUsd"]) * 100
    data = {"mode": "payment", "client_reference_id": str(user.id), "customer_email": user.email,
            "success_url": f"{front}/academy?session_id={{CHECKOUT_SESSION_ID}}", "cancel_url": f"{front}/academy",
            "metadata[product]": "academy", "metadata[user_id]": str(user.id),
            "payment_intent_data[metadata][product]": "academy", "payment_intent_data[metadata][user_id]": str(user.id),
            "line_items[0][quantity]": "1"}
    price = os.getenv("ACADEMY_STRIPE_PRICE_ID")
    if price:
        data["line_items[0][price]"] = price
    else:
        data.update({"line_items[0][price_data][currency]": "usd", "line_items[0][price_data][unit_amount]": str(cents),
                     "line_items[0][price_data][product_data][name]": "Voice Control Academy: Full Access",
                     "line_items[0][price_data][product_data][description]": "9 lessons, live practice with Rina, the Voice Control book, final assessment and certificate. One-time payment."})
    try:
        cs = _stripe("POST", "/checkout/sessions", data=data)
    except Exception as e:
        print(f"[academy] checkout failed: {e}")
        _err(502, "checkout_unavailable")
    return {"url": cs.get("url")}


class ClaimIn(BaseModel):
    sessionId: str


@router.post("/claim")
def claim(b: ClaimIn, user=Depends(get_current_user), db: Session = Depends(get_db)):
    """The student is back from Stripe. We ask Stripe itself whether this session was paid (never trust the browser)."""
    sid = (b.sessionId or "").strip()
    if not sid.startswith("cs_"):
        _err(400, "bad_request")
    try:
        cs = _stripe("GET", f"/checkout/sessions/{sid}")
    except Exception as e:
        print(f"[academy] claim lookup failed: {e}")
        _err(502, "stripe_unavailable")
    ref = str(cs.get("client_reference_id") or (cs.get("metadata") or {}).get("user_id") or "")
    mail = str((cs.get("customer_details") or {}).get("email") or cs.get("customer_email") or "").lower()
    if (ref and ref != str(user.id)) or (not ref and mail != (user.email or "").lower()):
        _err(403, "not_your_payment")
    if (cs.get("metadata") or {}).get("product") != "academy":
        _err(400, "bad_request")
    if cs.get("payment_status") != "paid":
        _err(402, "not_paid")                        # the page keeps asking for a few seconds (delayed methods)
    _grant(db, user.id, cs)
    return {"paid": True}


def _verify_stripe_sig(payload, header, secret, tolerance=300):
    ts, sigs = None, []
    for part in (header or "").split(","):
        k, _, v = part.strip().partition("=")
        if k == "t":
            ts = v
        elif k == "v1":
            sigs.append(v)
    if not ts or not sigs or not ts.isdigit() or abs(time.time() - int(ts)) > tolerance:
        return False
    exp = hmac.new(secret.encode(), ts.encode() + b"." + payload, hashlib.sha256).hexdigest()
    return any(hmac.compare_digest(exp, x) for x in sigs)


@router.post("/stripe-webhook")
async def stripe_webhook(request: Request, db: Session = Depends(get_db)):
    """Stripe -> us. Confirms the payment even if the student closed the browser before coming back.
    Events: checkout.session.completed, checkout.session.async_payment_succeeded, charge.refunded."""
    secret = os.getenv("ACADEMY_STRIPE_WEBHOOK_SECRET")
    if not secret:
        _err(503, "webhook_not_configured")
    body = await request.body()
    if not _verify_stripe_sig(body, request.headers.get("stripe-signature", ""), secret):
        _err(400, "bad_signature")
    try:
        ev = json.loads(body)
        obj = (ev.get("data") or {}).get("object") or {}
        typ = ev.get("type")
        if typ in ("checkout.session.completed", "checkout.session.async_payment_succeeded"):
            if (obj.get("metadata") or {}).get("product") == "academy" and obj.get("payment_status") == "paid":
                uid = obj.get("client_reference_id") or (obj.get("metadata") or {}).get("user_id")
                if uid and str(uid).isdigit():
                    _grant(db, int(uid), obj)
        elif typ == "charge.refunded" and obj.get("refunded"):
            pi = obj.get("payment_intent")
            row = db.query(AcademyAccess).filter_by(payment_intent=pi).first() if pi else None
            if row:
                row.status = "refunded"
                db.commit()
    except Exception as e:
        db.rollback()
        print(f"[academy] webhook {type(e).__name__}: {e}")
        _err(500, "webhook_failed")                   # Stripe retries
    return {"received": True}


# ════════════════════════════════════════════════════════════════════════════
#  THE BOOK
#  Paying students: the whole PDF.   Free students: ONLY an excerpt for Lesson 1 (PDF pages below), built from the full PDF.
#  The full PDF must be at  <backend>/private/voice-control.pdf  (or BOOK_PATH in .env). Nothing is served from a public folder.
# ════════════════════════════════════════════════════════════════════════════
BOOK_OFFSET = 6                      # the PDF has 6 pages of front matter: PDF page = printed page + 6
EXCERPT = dict(first=17, last=24)    # PDF pages = printed pages 11 to 18 ("Why British Theatre?" to the end of "Pausing")


def _book_path():
    return os.getenv("BOOK_PATH") or os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "private", "voice-control.pdf")


def _excerpt_path():
    return os.path.join(os.path.dirname(_book_path()), "voice-control-lesson1-excerpt.pdf")


def _ensure_excerpt():
    """Builds (once) a small PDF that holds only the Lesson 1 pages. Rebuilt if the full book is newer."""
    src, dst = _book_path(), _excerpt_path()
    if not os.path.exists(src):
        _err(404, "book_missing")
    if os.path.exists(dst) and os.path.getmtime(dst) >= os.path.getmtime(src):
        return dst
    try:
        from pypdf import PdfReader, PdfWriter
        r, w = PdfReader(src), PdfWriter()
        for i in range(EXCERPT["first"] - 1, min(EXCERPT["last"], len(r.pages))):
            w.add_page(r.pages[i])
        w.add_metadata({"/Title": "Voice Control · Lesson 1 excerpt", "/Author": "Sevil Velsha"})
        tmp = dst + f".{os.getpid()}.tmp"
        with open(tmp, "wb") as f:
            w.write(f)
        os.replace(tmp, dst)
    except HTTPException:
        raise
    except Exception as e:
        print(f"[academy] excerpt failed: {e}")
        _err(503, "excerpt_unavailable")
    return dst


def _book_sig(uid, exp, scope):
    return hmac.new(os.getenv("SECRET_KEY", "x").encode(), f"book:{uid}:{exp}:{scope}".encode(), hashlib.sha256).hexdigest()[:32]


@router.get("/book-link")
def book_link(page: int = 0, user=Depends(get_current_user), db: Session = Depends(get_db)):
    """A signed link valid for 2 hours. `page` = the PRINTED page the student wants to open; the answer says which page of the file that is.
    Free students always get the Lesson 1 excerpt, paying students the full book."""
    paid = _access(db, user)["paid"]
    if not os.path.exists(_book_path()):
        _err(404, "book_missing")
    if paid:
        scope, pdf_page = "full", (page + BOOK_OFFSET if page > 0 else 1)
    else:
        _ensure_excerpt()
        first_printed = EXCERPT["first"] - BOOK_OFFSET
        scope, pdf_page = "l1", (page - first_printed + 1 if first_printed <= page <= EXCERPT["last"] - BOOK_OFFSET else 1)
    exp = int(time.time()) + 7200
    return {"url": f"/academy/book/{user.id}.{exp}.{scope}.{_book_sig(user.id, exp, scope)}", "page": pdf_page, "excerpt": scope == "l1"}


@router.get("/book/{token}")
def book_file(token: str):
    from fastapi.responses import FileResponse
    try:
        uid, exp, scope, sig = token.split(".")
        ok = scope in ("full", "l1") and int(exp) > time.time() and hmac.compare_digest(sig, _book_sig(uid, exp, scope))
    except Exception:
        ok, scope = False, ""
    if not ok:
        _err(403, "book_link_expired")
    path = _book_path() if scope == "full" else _ensure_excerpt()
    name = "Voice-Control-Sevil-Velsha.pdf" if scope == "full" else "Voice-Control-Lesson-1-Excerpt.pdf"
    return FileResponse(path, media_type="application/pdf", filename=name, headers={"Content-Disposition": f'inline; filename="{name}"'})


# ════════════════════════════════════════════════════════════════════════════
#  DEMO RECORDINGS  (the "less effective" / "more effective" Play buttons)
#  The page first tries the static file  public/lesson-N-flat.mp3 / lesson-N-guided.mp3.  If it is missing, it asks THIS endpoint:
#  1) a file in DEMO_AUDIO_DIR (default <backend>/private/demo)   2) otherwise the clip is created once (ElevenLabs, else OpenAI voice)
#  and cached on disk, so every replay afterwards is a plain file and costs nothing.
# ════════════════════════════════════════════════════════════════════════════
_B = lambda sec: f' <break time="{sec}s" /> '
_FLAT = {"stability": 0.95, "similarity_boost": 0.8, "style": 0.0, "speed": 1.12}     # even, a little hurried
_GUIDED = {"stability": 0.45, "similarity_boost": 0.8, "style": 0.35}                   # expressive
DEMO_CLIPS = {
    (1, "flat"): ("I thought I'd missed my chance. Then the phone rang.", _FLAT),
    (1, "guided"): (f"I thought I'd missed my chance.{_B(1.2)}Then the phone rang.", _GUIDED),
    (2, "flat"): ("I believe we have the right solution?", _FLAT),
    (2, "guided"): ("I believe we have the right solution.", _GUIDED),
    (3, "flat"): ("We increased revenue by thirty percent in six months.", _FLAT),
    (3, "guided"): (f"We increased revenue by{_B(0.25)}THIRTY PERCENT{_B(0.3)}in six months.", _GUIDED),
    (4, "flat"): ("We reviewed the proposal, discussed the risks and agreed on the next steps.", _FLAT),
    (4, "guided"): (f"We reviewed the proposal{_B(0.5)}discussed the risks{_B(0.5)}and agreed on the next steps.", _GUIDED),
    (5, "flat"): ("I've been waiting for this moment for so long, and I can't believe it's finally happening!", _FLAT),
    (5, "guided"): (f"I've been waiting for this moment for so long{_B(0.4)}and I can't believe it's finally happening!", _GUIDED),
    (6, "flat"): ("We've finally completed the project, and I can't wait to show you what we've achieved!", _FLAT),
    (6, "guided"): (f"We've finally completed the project{_B(0.4)}and I can't wait to show you what we've achieved!", _GUIDED),
    (7, "flat"): ("Our decision is based on facts, and we are prepared to stand by it?", _FLAT),
    (7, "guided"): (f"Our decision is based on FACTS.{_B(0.7)}And we are prepared to STAND BY IT.", _GUIDED),
    (8, "flat"): ("Today, we are introducing a revolutionary technology that will change the way people communicate.", _FLAT),
    (8, "guided"): (f"Today,{_B(0.5)}we are introducing a revolutionary technology{_B(0.5)}that will change the way people communicate.", _GUIDED),
}
_demo_locks = {}


def _demo_dir():
    d = os.getenv("DEMO_AUDIO_DIR") or os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "private", "demo")
    os.makedirs(d, exist_ok=True)
    return d


def _make_clip(text, vs):
    key = os.getenv("ELEVENLABS_API_KEY")
    if key:
        voice = os.getenv("ELEVENLABS_VOICE_ID", "EXAVITQu4vr4xnSDxMaL")
        with httpx.Client(timeout=90) as c:
            r = c.post(f"https://api.elevenlabs.io/v1/text-to-speech/{voice}", headers={"xi-api-key": key, "accept": "audio/mpeg"},
                       json={"text": text, "model_id": "eleven_multilingual_v2", "voice_settings": vs})
        if r.status_code < 300:
            return r.content
        print(f"[academy] elevenlabs {r.status_code}: {r.text[:200]}")
    if os.getenv("OPENAI_API_KEY"):
        import re
        plain = re.sub(r"<break[^>]*/>", " ... ", text)
        with httpx.Client(timeout=90) as c:
            r = c.post("https://api.openai.com/v1/audio/speech", headers={"Authorization": f"Bearer {os.getenv('OPENAI_API_KEY')}"},
                       json={"model": os.getenv("OPENAI_TTS_MODEL", "tts-1"), "voice": os.getenv("OPENAI_TTS_VOICE", "nova"), "input": plain,
                             "speed": 1.1 if vs is _FLAT else 0.95})
        if r.status_code < 300:
            return r.content
        print(f"[academy] openai tts {r.status_code}: {r.text[:200]}")
    return None


@router.get("/demo/{lesson}/{key}.mp3")
def demo_audio(lesson: int, key: str):
    from fastapi.responses import FileResponse
    clip = DEMO_CLIPS.get((lesson, key))
    if not clip:
        _err(404, "not_found")
    path = os.path.join(_demo_dir(), f"lesson-{lesson}-{key}{'-v2' if lesson == 7 else ''}.mp3")     # lesson 7: new file name, so the old wrong clip is never served again
    if not os.path.exists(path):
        lock = _demo_locks.setdefault(path, threading.Lock())
        with lock:
            if not os.path.exists(path):
                audio = _make_clip(*clip)
                if not audio:
                    _err(404, "recording_unavailable")
                tmp = path + ".tmp"
                with open(tmp, "wb") as f:
                    f.write(audio)
                os.replace(tmp, path)
    return FileResponse(path, media_type="audio/mpeg", headers={"Cache-Control": "public, max-age=86400"})


# ════════════════════════════════════════════════════════════════════════════
#  SUPPORT / TALK TO THE FOUNDER   (AI answers first; a person is reached by email)
# ════════════════════════════════════════════════════════════════════════════
SUPPORT_EMAIL = lambda: os.getenv("SUPPORT_EMAIL", "info@voicecontrol.tech")
_FACTS = """You are the AI assistant inside Voice Control AI Academy (voicecontrol.tech/academy), a structured voice-training programme by Sevil Velsha, based on eight years of research into English intonation and her book "Voice Control: Speak with Confidence, Influence, and Authority".
Facts you may use:
- Nine core lessons: 1 The Power of a Pause, 2 How Pitch Changes Meaning, 3 Stress the Word That Matters, 4 Pace and Rhythm, 5 Express Genuine Joy, 6 Show Enthusiasm with Control, 7 Sound Calm and Confident, 8 Hold Attention When You Speak, 9 Final Assessment.
- Lesson 1 is free. The full Academy (all nine lessons, live practice with Rina, the Voice Control book, the final assessment and certificate) is a one-time payment of $69, no subscription. Lessons stay open for life.
- Each lesson: Learn, Watch and Listen (press Play), Practise Independently, Practise with Rina (live AI coach on video, paying students only, microphone needed), What you learned, Learn from World Leaders.
- Rina: up to 2 minutes and 2 attempts per lesson; the final spoken assessment is up to 3 minutes. Rina sessions are valid for 90 days from the payment. Independent practice is unlimited. Allow the microphone in the browser. Chrome or Safari on a recent device work best.
- Certificate: pass the Final Assessment, a 10-question knowledge quiz (80% to pass, unlimited retakes) and a spoken assessment with Rina in Lesson 9. The personalised PDF certificate then appears on the dashboard.
- Students can read Sevil's book Voice Control from the links in each lesson.
Rules: be warm, brief (max 5 sentences) and honest. If you do not know something, or the student has a billing/account problem, or asks for Sevil personally, say a person can help and tell them to press "Talk to a person". Never invent prices, dates or policies. Never claim to be Sevil or a human."""
_rate = {}


def _rate_ok(key, n, secs):
    now = time.time()
    arr = [x for x in _rate.get(key, []) if now - x < secs]
    if len(arr) >= n:
        _rate[key] = arr
        return False
    arr.append(now)
    _rate[key] = arr
    return True


def _smtp_send(to, subject, body, reply_to=None):
    host, user, pw = os.getenv("SMTP_HOST", "smtp.hostinger.com"), os.getenv("SMTP_USER", ""), os.getenv("SMTP_PASS", "")
    port = int(os.getenv("SMTP_PORT", "465"))
    if not (user and pw):
        raise RuntimeError("SMTP_USER / SMTP_PASS are not set in the backend .env")
    msg = EmailMessage()
    msg["From"] = os.getenv("FROM_EMAIL") or user
    msg["To"] = to
    msg["Subject"] = subject
    if reply_to:
        msg["Reply-To"] = reply_to
    msg.set_content(body)
    if port == 465:
        with smtplib.SMTP_SSL(host, port, context=ssl.create_default_context(), timeout=20) as s:
            s.login(user, pw)
            s.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=20) as s:
            s.starttls(context=ssl.create_default_context())
            s.login(user, pw)
            s.send_message(msg)


class SupportIn(BaseModel):
    mode: str = "support"            # support | founder
    message: str = ""
    history: list = []


def _clean_history(h):
    out = []
    for m in (h or [])[-12:]:
        if isinstance(m, dict) and m.get("role") in ("user", "ai") and str(m.get("text", "")).strip():
            out.append({"role": m["role"], "text": str(m["text"])[:1000]})
    return out


@router.post("/support/chat")
def support_chat(b: SupportIn, user=Depends(get_current_user)):
    text = (b.message or "").strip()[:1000]
    if not text:
        _err(400, "empty")
    if not _rate_ok(f"c{user.id}", 20, 600):
        _err(429, "slow_down")
    msgs = [{"role": "system", "content": _FACTS + (
        "\nThe student chose 'Talk to the Founder': they want to ask Sevil something. Explain kindly that you are the AI assistant, answer what you can about the course, and if they want Sevil herself, tell them to press 'Talk to a person' so their message is emailed to her team." if b.mode == "founder" else "")}]
    for m in _clean_history(b.history):
        msgs.append({"role": "assistant" if m["role"] == "ai" else "user", "content": m["text"]})
    msgs.append({"role": "user", "content": text})
    try:
        from openai import OpenAI
        r = OpenAI(api_key=os.getenv("OPENAI_API_KEY")).chat.completions.create(
            model=os.getenv("SUPPORT_MODEL", "gpt-4o-mini"), temperature=0.4, max_tokens=300, messages=msgs)
        return {"reply": (r.choices[0].message.content or "").strip()}
    except Exception as e:
        print(f"[academy] support chat failed: {e}")
        return {"reply": "I could not answer just now. Please press \"Talk to a person\" and your message will be emailed to our team.", "fallback": True}


@router.post("/support/human")
def support_human(b: SupportIn, user=Depends(get_current_user)):
    """Emails the conversation to info@voicecontrol.tech. Reply-To is the student's own address, so the team answers from the mail app."""
    if not _rate_ok(f"h{user.id}", 4, 3600):
        _err(429, "slow_down")
    note = (b.message or "").strip()[:2000]
    lines = [("Student" if m["role"] == "user" else "AI assistant") + ": " + m["text"] for m in _clean_history(b.history)]
    if note:
        lines.append("Student: " + note)
    to = SUPPORT_EMAIL()
    who = "Message for Sevil (Talk to the Founder)" if b.mode == "founder" else "Support request"
    body = (f"{who}\nFrom: {user.name or 'Student'} <{user.email}>\nSent: {datetime.now(timezone.utc).strftime('%d %b %Y %H:%M UTC')}\n"
            "Reply to this email: your answer goes straight to the student.\n\n" + "\n\n".join(lines))
    try:
        threading.Thread(target=lambda: _smtp_send(to, f"Academy {'founder message' if b.mode == 'founder' else 'support'}: {user.email}", body, reply_to=user.email), daemon=True).start()
    except Exception as e:
        print(f"[academy] support mail failed: {e}")
        _err(502, "mail_failed")
    return {"ok": True, "message": "We've received your message. We'll reply to your email address within 24 hours."}


@router.get("/admin/test-certificate")
def test_certificate(email: str, secret: str = "", db: Session = Depends(get_db)):
    """For you only: sends a REAL certificate email (same design, sender, subject and PDF as a graduate gets) to a registered user's address.
    Nothing is saved, no certificate is issued. Open: /academy/admin/test-certificate?secret=<ACADEMY_ADMIN_SECRET or CRON_SECRET>&email=<registered email>"""
    sec = os.getenv("ACADEMY_ADMIN_SECRET") or os.getenv("CRON_SECRET")
    if not sec or not hmac.compare_digest(secret, sec):
        _err(403, "forbidden")
    user = db.query(models.User).filter(func.lower(models.User.email) == email.strip().lower()).first()
    if not user:
        _err(404, "not_found")
    ok = send_certificate_email(user, (user.name or "Student").strip(), "VCA-TEST-0001", _now(), db)
    return {"sent": bool(ok), "to": user.email, "name": (user.name or "Student").strip(), "note": "Check the inbox AND the spam folder. The PDF is attached."}


@router.get("/certificate")
def certificate(user=Depends(get_current_user), db: Session = Depends(get_db)):
    cert = maybe_issue_certificate(db, user) or db.query(AcademyCertificate).filter_by(user_id=user.id).first()
    if not cert:
        _err(403, "not_completed")
    pdf = build_certificate_pdf(cert.student_name, cert.number, _aware(cert.issued_at))
    return Response(content=pdf, media_type="application/pdf",
                    headers={"Content-Disposition": f'attachment; filename="Voice-Control-AI-Academy-Certificate-{cert.number}.pdf"'})


@router.get("/verify/{number}")
def verify(number: str, db: Session = Depends(get_db)):
    """Public: confirms a certificate number is genuine."""
    cert = db.query(AcademyCertificate).filter_by(number=number.strip().upper()).first()
    if not cert:
        return {"valid": False}
    return {"valid": True, "name": cert.student_name, "program": CONFIG["programName"], "issuedAt": _aware(cert.issued_at).date().isoformat()}
