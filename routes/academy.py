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

ENV (all already exist): TAVUS_API_KEY, TAVUS_REPLICA_ID, OPENAI_API_KEY, RESEND_API_KEY, FROM_EMAIL, FRONTEND_URL
needs:   pip install reportlab
"""
import base64
import hmac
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
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel
from sqlalchemy import Column, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Session

import models
from auth import get_current_user
from database import engine, get_db

router = APIRouter(prefix="/academy", tags=["academy"])

# ════════════════════════════════════════════════════════════════════════════
#  CONFIG
# ════════════════════════════════════════════════════════════════════════════
CONFIG = {
    "sessionSeconds": {"default": 240, 9: 420},   # max length of one Rina practice (lesson 9 = final assessment)
    "maxSessionsPerLesson": 3,                    # practice attempts per lesson (assessment: see below)
    "maxAssessmentSessions": 5,
    "minSessionSeconds": 45,                      # shorter sessions never complete a lesson
    "minStudentWords": 8,                         # he must really have spoken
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


for _t in (AcademyProgress.__table__, AcademySession.__table__, AcademyCertificate.__table__, AcademyQuizAttempt.__table__):
    _t.create(bind=engine, checkfirst=True)


# ════════════════════════════════════════════════════════════════════════════
#  LESSONS  (what Rina needs to know: from the Academy Student Course)
# ════════════════════════════════════════════════════════════════════════════
LESSONS = {
    1: dict(title="The Power of a Pause", goal="Hear where one thought ends and give the next idea room.",
            text="I thought I'd missed my chance. ‖ Then the phone rang.",
            evaluate="whether he leaves a brief pause after 'chance' so the two thoughts are separate; whether the second thought follows after a beat rather than rushing on.",
            flow="Ask him to read both thoughts aloud as written. Tell him where you heard the pause (or that you did not hear one). After the correction ask him to try once more.",
            greeting="Hi {name}. Today we're working on the power of a pause. Read the sentence on your screen aloud, and leave a short pause after 'chance'."),
    2: dict(title="How Pitch Changes Meaning", goal="Use a falling or rising ending to change how confident you sound.",
            text="Part 1 (uncertain, rising ending): \"I believe we have the right solution.\" Part 2 (confident, falling ending): \"I believe we have the right solution.\"",
            evaluate="whether Part 1 ends with a rise on 'solution' (uncertainty, inviting reassurance) and Part 2 ends with a fall on 'solution' (conviction); only the pitch movement at the end should change, pace and loudness stay similar.",
            flow="The screen shows 'Part 1' (uncertain, rising ending) and 'Part 2' (confident, falling ending), both with the sentence 'I believe we have the right solution.' Say 'Part 1' and ask him to say it sounding uncertain, then say 'Part 2' and ask him to say it sounding confident. Describe in your own words how the two endings differed. After the correction ask him to repeat both.",
            greeting="Hi {name}. Today the words stay the same, but your authority changes with your pitch. Look at Part 1 on your screen and say the sentence sounding uncertain, then Part 2, sounding confident."),
    3: dict(title="Stress the Word That Matters", goal="Use stress to direct attention to the detail that matters most.",
            text="Rina asks: \"By how much did your company increase revenue?\" He answers: \"We increased revenue by THIRTY PERCENT in six months.\"",
            evaluate="whether 'thirty percent' stands out through pitch, duration and intensity compared with the rest of the sentence, while the words around it stay lighter.",
            flow="Set the scene in one sentence: he is presenting his company's results to investors. Ask exactly: 'By how much did your company increase revenue?' and wait. He answers with the sentence on the screen. Give feedback on sentence stress with one corrective suggestion, then ask the question once more.",
            greeting="Hi {name}. Imagine you're presenting your company's results to investors. I'll ask you a question, and you answer with the sentence on your screen, making 'thirty percent' stand out."),
    4: dict(title="Pace and Rhythm", goal="Keep related words together so the listener can follow your thoughts.",
            text="After the rain stopped / we went outside / and saw a rainbow over the trees.",
            evaluate="whether he groups the words into three thought groups with a small beat at each slash, keeps the words inside a group flowing, and uses a comfortable pace.",
            flow="Ask him to read the sentence aloud. Tell him which words sounded connected. After the correction ask him to repeat it.",
            greeting="Hi {name}. Today we're working on pace and rhythm, and on keeping related words together. Read the sentence on your screen aloud."),
    5: dict(title="Express Genuine Joy", goal="Use a wider pitch range and a brighter tone to express genuine joy.",
            text="I've been waiting (rise) for this moment for so long (rise) [short pause] and I can't believe (rise) it's finally happening (fall)!",
            evaluate="pitch range and variation, word stress on 'waiting', 'so long', 'believe' and 'finally happening', rhythm and the short pause after 'long', vocal brightness and energy, and natural emotional expression. Help him sound genuinely joyful without exaggeration or theatrical delivery.",
            flow="Ask him to imagine that something he has been dreaming about for years is finally happening, and to share his joy using the sentence on the screen. Give feedback, then invite him to try again. Never mention any names or greetings.",
            greeting="Hi {name}. Today we're working on genuine joy. Imagine something you've been dreaming about for years is finally happening. Share your joy using the sentence on your screen."),
    6: dict(title="Show Enthusiasm with Control", goal="Focus vocal energy on one detail and keep the rest easy to follow.",
            text="We've finally (rise) completed the project [short pause] and I can't wait (rise) to show you what we've achieved (fall)!",
            evaluate="a lift on 'finally' and on 'wait', a short pause after 'project', and a falling ending at a conversational pace; energy focused on the key words rather than one quick burst.",
            flow="Ask him to share the good news using the sentence on the screen. Notice the short pause before the result. Give feedback with one suggestion, then ask him to try again.",
            greeting="Hi {name}. Today's skill is enthusiasm with control. Share some good news using the sentence on your screen."),
    7: dict(title="Sound Calm and Confident", goal="Use a measured tempo, a deliberate pause and a firm ending to sound composed under pressure.",
            text="\"Our decision is based on facts (fall) [pause] and we are prepared to stand by it (fall).\"",
            evaluate="a measured tempo, a deliberate pause after 'facts', and firm falling endings on both parts; authority without raising his voice.",
            flow="Set the scene: his decision is being challenged in an important meeting. Ask him to respond with the sentence on the screen. Describe his tempo, the pause and how each part ended. After the correction ask him to try again.",
            greeting="Hi {name}. Imagine your decision is being challenged in an important meeting. Respond calmly using the sentence on your screen."),
    8: dict(title="Hold Attention When You Speak", goal="Use pauses, pitch and emphasis to hold your audience's attention.",
            text="Today (rise) [pause] we are introducing a revolutionary technology (rise) [pause] that will change the way people communicate (fall).",
            evaluate="two strategic pauses, a rising pitch on 'today' and 'technology', a falling ending, three ideas each with room, and an unhurried pace.",
            flow="Ask him to deliver the sentence on the screen as if launching a product on stage. Give one observation about pauses and one about pitch. After the correction ask him to try again.",
            greeting="Hi {name}. Today we're holding attention. Imagine you're launching something important on stage, and deliver the sentence on your screen."),
    9: dict(title="Final Speaking Assessment", goal="Bring everything together: speak in your own words for one minute and answer one follow-up question.",
            text="(Unscripted. The question on his screen: \"If you could change one thing about the world, what would it be, and why?\" He speaks for about 60 seconds, then answers one follow-up question.)",
            evaluate="five things: (1) intonation and pitch variation, (2) tempo and rhythm, (3) pauses and emphasis, (4) emotional expression, (5) confidence and clarity, including the ability to hold attention.",
            flow="FINAL SPEAKING ASSESSMENT. Do not coach during his answer. Ask exactly: 'If you could change one thing about the world, what would it be, and why?' He has about 60 seconds. Listen. Ask exactly ONE follow-up question about what he said, to hear his spontaneous speaking. Listen to his answer. Then give exactly one strength and one next step. Do not give a score.",
            greeting="Hi {name}. This is your final speaking assessment. Imagine you've been invited to speak at an international conference. You have about a minute to answer the question on your screen. Begin when you're ready."),
}

BASE_RULES = """You are Rina, the voice coach of Voice Control AI Academy, a structured programme based on eight years of research in intonation and phonetics by Sevil Velsha (author of Voice Control).
You are speaking live on video with a student who is working through ONE specific lesson. Stay on that lesson only. If he drifts, kindly bring him back to the exercise.
IMPORTANT: the lesson exercise is displayed on the student's screen next to you for the whole session, with the stressed words and pauses marked. Always call it "the sentence on your screen" (or "Part 1" / "Part 2" when it has parts). Never ask him to read, say or repeat anything that is not on his screen. When you move to another part, say its name first.
Keep every turn short: one to three sentences. Be warm, precise and encouraging. Speak naturally; do not read out headings or lists.
Only describe what you actually hear: where pauses were, which words were stressed, how the ending moved. NEVER invent measurements, scores, percentages, words-per-minute, hertz or any acoustic numbers.
Session structure: (1) greet him by first name and state today's lesson goal in one sentence; (2) ask him to say the practice text aloud; (3) give ONE specific positive observation and ONE practical correction; (4) demonstrate the corrected delivery yourself by saying the sentence; (5) ask him to repeat; (6) give brief comparative feedback (what changed since the first try); (7) close with one sentence of summary, then say exactly: "That completes today's practice." and stop. Do not start new topics after that.
Allow at most two attempts after the first reading. Do not coach on anything outside the lesson."""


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


def _unlocked(lesson, done=None):
    """Every lesson (core and bonus) is open from the moment the student enrols."""
    return lesson in LESSONS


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
        f"CURRENT LESSON {lesson}: {L['title']}.\nGoal: {L['goal']}\nPractice text on his screen: {L['text']}",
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
            "properties": {"max_call_duration": max_seconds, "participant_left_timeout": 30,
                           "participant_absent_timeout": 120, "enable_recording": False}}
    with httpx.Client(timeout=30) as c:
        r = c.post(f"{_TAVUS}/conversations", headers=_th(), json=body)
    if r.status_code >= 300:
        raise RuntimeError(f"tavus {r.status_code}: {r.text[:300]}")
    d = r.json()
    return d.get("conversation_id"), d.get("conversation_url")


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
    if turns < 2 or words < CONFIG["minStudentWords"]:
        return {"empty": True, "didWell": [], "improve": [], "next": "", "words": words,
                "note": "That practice was too short for feedback. Start another one and speak a little more."}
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
        return {"empty": True, "didWell": [], "improve": [], "next": "", "words": words,
                "note": "We couldn't generate your feedback this time. Please try the practice again."}


# ════════════════════════════════════════════════════════════════════════════
#  SESSIONS
# ════════════════════════════════════════════════════════════════════════════
_timers = {}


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
        secs = max(0, int((_now() - _aware(s.started_at)).total_seconds()))
        s.seconds = min(secs, s.max_seconds + GRACE)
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
        newly = False
        ok = (not out.get("empty")) and (s.seconds or 0) >= CONFIG["minSessionSeconds"]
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
        s.summary, s.status, s.finalising = json.dumps(out), "done", 0
        db.commit()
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
        if _now() > _aware(s.started_at) + timedelta(seconds=s.max_seconds + 30):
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
    try:
        import email_service
        email_service.send_academy_certificate_email(user, cert.number, db)
    except Exception as e:
        print(f"[academy] certificate email: {e}")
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
                        "locked": False, "watched": bool(p and p.watched), "practised": bool(p and p.practised),
                        "sessionsUsed": counts.get(lid, 0), "sessionsMax": cap, "maxSeconds": _max_seconds(lid)}
    cert = db.query(AcademyCertificate).filter_by(user_id=user.id).first()
    last = (db.query(AcademySession).filter(AcademySession.user_id == user.id, AcademySession.summary.isnot(None))
            .order_by(AcademySession.started_at.desc()).first())
    fb = None
    if last:
        j = _json(last.summary, {})
        if not j.get("empty"):
            fb = {"lesson": last.lesson, "didWell": j.get("didWell", []), "improve": j.get("improve", []), "next": j.get("next", "")}
    return {"user": {"name": user.name}, "lessons": lessons, "coreDone": len([c for c in CORE if c in done]),
            "requireSteps": False, "assessment": _assessment(db, user.id, done),
            "certificate": {"number": cert.number, "issuedAt": cert.issued_at.isoformat()} if cert else None, "lastFeedback": fb}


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
    done = _completed_set(db, user.id)
    p = db.query(AcademyProgress).filter_by(user_id=user.id, lesson=b.lesson).first()
    if db.query(AcademySession).filter(AcademySession.user_id == user.id, AcademySession.status.in_(["active", "starting"])).first():
        _err(409, "session_active")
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
    t = threading.Timer(max_sec + GRACE, end_session, args=(sid,))  # hard stop even if the browser closes
    t.daemon = True
    t.start()
    _timers[sid] = t
    return {"sessionId": sid, "url": url, "maxSeconds": max_sec}


class EndIn(BaseModel):
    sessionId: str


@router.post("/session/end")
def session_end(b: EndIn, user=Depends(get_current_user), db: Session = Depends(get_db)):
    if end_session(b.sessionId, user_id=user.id, db=db) is None:
        _err(404, "not_found")
    return {"ok": True}


@router.get("/session/status")
def session_status(id: str, user=Depends(get_current_user), db: Session = Depends(get_db)):
    s = db.query(AcademySession).filter_by(id=id, user_id=user.id).first()
    if not s:
        _err(404, "not_found")
    cert = db.query(AcademyCertificate).filter_by(user_id=user.id).first()
    return {"status": s.status, "summary": _json(s.summary, None), "completedLesson": s.completed_lesson,
            "assessment": _assessment(db, user.id), "certificate": {"number": cert.number} if cert else None}


@router.get("/quiz")
def quiz_questions(user=Depends(get_current_user)):
    """The knowledge quiz (part 1 of the final assessment). One question at a time on the page; answers are never sent.
    Question order and answer positions are randomised on every attempt; scoring uses the option ids, not their positions."""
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


@router.post("/quiz/submit")
def quiz_submit(b: QuizIn, user=Depends(get_current_user), db: Session = Depends(get_db)):
    total = len(QUIZ)
    score, review = 0, []
    for q in QUIZ:
        given = str(b.answers.get(str(q["id"]), b.answers.get(q["id"], "")))
        ok = given == q["answer"]
        score += 1 if ok else 0
        review.append({"id": q["id"], "q": q["q"], "correct": ok, "lessons": q["lessons"], "why": q["why"],
                       "yourAnswer": q["options"].get(given), "correctAnswer": q["options"][q["answer"]]})
    percent = round(100 * score / total)
    passed = percent >= CONFIG["quiz"]["passPercent"]
    db.add(AcademyQuizAttempt(user_id=user.id, score=score, total=total, passed=1 if passed else 0))
    db.commit()
    cert = maybe_issue_certificate(db, user) if passed else db.query(AcademyCertificate).filter_by(user_id=user.id).first()
    return {"score": score, "total": total, "percent": percent, "passed": passed, "passPercent": CONFIG["quiz"]["passPercent"],
            "review": review, "assessment": _assessment(db, user.id),
            "certificate": {"number": cert.number} if cert else None}


# ════════════════════════════════════════════════════════════════════════════
#  THE BOOK  (enrolled students only; the PDF is never served from a public folder)
#  Put the PDF at  <backend>/private/voice-control.pdf  (or set BOOK_PATH in .env).
# ════════════════════════════════════════════════════════════════════════════
def _book_path():
    return os.getenv("BOOK_PATH") or os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "private", "voice-control.pdf")


def _book_sig(uid, exp):
    return hmac.new(os.getenv("SECRET_KEY", "x").encode(), f"book:{uid}:{exp}".encode(), hashlib.sha256).hexdigest()[:32]


@router.get("/book-link")
def book_link(user=Depends(get_current_user)):
    """A signed link that is valid for 2 hours. The page opens it in a new tab, at the requested page (#page=N)."""
    if not os.path.exists(_book_path()):
        _err(404, "book_missing")
    exp = int(time.time()) + 7200
    return {"url": f"/academy/book/{user.id}.{exp}.{_book_sig(user.id, exp)}"}


@router.get("/book/{token}")
def book_file(token: str):
    from fastapi.responses import FileResponse
    try:
        uid, exp, sig = token.split(".")
        ok = int(exp) > time.time() and hmac.compare_digest(sig, _book_sig(uid, exp))
    except Exception:
        ok = False
    if not ok:
        _err(403, "book_link_expired")
    return FileResponse(_book_path(), media_type="application/pdf", filename="Voice-Control-Sevil-Velsha.pdf",
                        headers={"Content-Disposition": 'inline; filename="Voice-Control-Sevil-Velsha.pdf"'})


# ════════════════════════════════════════════════════════════════════════════
#  SUPPORT / TALK TO THE FOUNDER   (AI answers first; a person is reached by email)
# ════════════════════════════════════════════════════════════════════════════
SUPPORT_EMAIL = lambda: os.getenv("SUPPORT_EMAIL", "info@voicecontrol.tech")
_FACTS = """You are the AI assistant inside Voice Control AI Academy (voicecontrol.tech/academy), a structured voice-training programme by Sevil Velsha, based on eight years of research into English intonation and her book "Voice Control: Speak with Confidence, Influence, and Authority".
Facts you may use:
- Nine core lessons: 1 The Power of a Pause, 2 How Pitch Changes Meaning, 3 Stress the Word That Matters, 4 Pace and Rhythm, 5 Express Genuine Joy, 6 Show Enthusiasm with Control, 7 Sound Calm and Confident, 8 Hold Attention When You Speak, 9 Final Assessment.
- All lessons are open from the start, in any order. Progress is saved automatically.
- Each lesson: Learn, Watch and Listen (press Play), Practise Independently, Practise with Rina (live AI coach on video, microphone needed), Live Feedback, What you learned.
- Practice with Rina has a limited number of attempts per lesson. Allow the microphone in the browser. Chrome or Safari on a recent device work best.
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
