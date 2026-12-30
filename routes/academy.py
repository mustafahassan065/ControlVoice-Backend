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
import io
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
    "assessment": {"minWords": 50, "passCriteria": 3},   # of 5 criteria (pace, phrasing, pauses, emphasis, mainPoint)
    "programName": "Voice Control AI Academy",
}
CORE = list(range(1, 10))
BONUS = [10, 11, 12]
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
            text="I thought I'd missed my chance. Then the phone rang.",
            evaluate="whether he leaves a brief pause after 'chance' so the two thoughts are separate; whether the second thought follows after a beat rather than rushing on.",
            flow="Ask him to read both thoughts aloud as written. Tell him where you heard the pause (or that you did not hear one). After the correction ask him to try once more.",
            greeting="Hi {name}. Today we're working on the power of a pause. I'll listen to where one thought ends and the next begins. Ready? Read the two sentences on your screen out loud."),
    2: dict(title="How Pitch Changes Meaning", goal="Use a falling and rising ending to express different intentions.",
            text="Confirm: \"You're coming tomorrow.\" (falling ending)   Check: \"You're coming tomorrow?\" (rising ending)",
            evaluate="whether the statement ends with a fall and the question ends with a rise; pace and loudness should stay similar, only the pitch movement at the end changes.",
            flow="The screen shows 'Part 1 - Confirm' and 'Part 2 - Check'. Ask him to say Part 1 (the statement), then Part 2 (the question). Describe how the two endings differed. After the correction ask him to repeat both.",
            greeting="Hi {name}. Today the words stay the same, but the meaning changes with your pitch. Say the statement first, then the question."),
    3: dict(title="Stress the Word That Matters", goal="Use stress to direct attention to the detail that answers the question.",
            text="I wanted the blue one.",
            evaluate="whether the stressed word answers the question: stress 'I' when you ask 'Who wanted it?', stress 'blue' when you ask 'Did you want the red one?'.",
            flow="The screen shows 'Part 1' (you ask 'Who wanted it?') and 'Part 2' (you ask 'Did you want the red one?'). Say 'Part 1' before the first question and 'Part 2' before the second. He answers 'I wanted the blue one.' each time, moving the stress. Give feedback on each answer, then let him try once more.",
            greeting="Hi {name}. Today we'll move the stress to change what the listener notices. I'll ask a question, and you answer with the sentence on your screen."),
    4: dict(title="Pace and Rhythm", goal="Keep related words together so the listener can follow your thoughts.",
            text="After the rain stopped / we went outside / and saw a rainbow over the trees.",
            evaluate="whether he groups the words into three thought groups with a small beat at each slash, keeps the words inside a group flowing, and uses a comfortable pace.",
            flow="Ask him to read the sentence aloud. Tell him which words sounded connected. After the correction ask him to repeat it.",
            greeting="Hi {name}. Today we're working on pace and rhythm, and on keeping related words together. Read the sentence on your screen aloud."),
    5: dict(title="Express Warmth and Joy", goal="Use a gentle pitch lift to make a greeting feel personal.",
            text="Hey, Maya. I'm glad you're here.",
            evaluate="whether there is a gentle lift on 'Maya' and a relaxed, warm ending; whether the greeting sounds personal rather than even and flat.",
            flow="Ask him to greet Maya as if she has just walked into the room. After the correction ask him to try again.",
            greeting="Hi {name}. Today we're making a greeting feel personal. Imagine Maya has just walked into the room. Greet her."),
    6: dict(title="Show Enthusiasm with Control", goal="Focus vocal energy on one detail and keep the rest easy to follow.",
            text="We finally finished it, and I can show you how it works.",
            evaluate="whether there is a slight lift on 'finally' and the ending is said at a conversational pace, rather than one quick burst.",
            flow="Ask him to tell you the good news using the sentence. Give the last few words as much time as they need. After the correction ask him to try again.",
            greeting="Hi {name}. Today's skill is enthusiasm with control. Tell me some good news using the sentence on your screen."),
    7: dict(title="Sound Calm and Confident", goal="Take a beat before answering and finish your thought clearly.",
            text="Yes. I'll start with the main point, then give an example.",
            evaluate="whether he waits a brief beat after your question before answering and carries the answer at a steady pace through the final phrase.",
            flow="The screen shows your question and his answer. Ask 'Are you ready to share your idea?' and wait. Tell him whether he took a beat before answering. After the correction ask the question again.",
            greeting="Hi {name}. Today we're practising calm and confident answers. I'll ask you a question. Take a beat, then answer with the sentence on your screen."),
    8: dict(title="Hold Attention When You Speak", goal="Use phrasing, pitch, and stress to make your takeaway stand out.",
            text="I almost gave up on learning to swim. / Then I tried practicing for ten minutes at a time. / By the end of the summer, I could swim a full length of the pool.",
            evaluate="whether there are three separate thought groups with room between them, and whether 'full length' is emphasised as the takeaway.",
            flow="Ask him to tell you the story as he would tell a friend. After the correction ask him to tell it again.",
            greeting="Hi {name}. Today you'll tell me a short story and make the takeaway stand out. Tell it as you would tell a friend."),
    9: dict(title="Speak in Your Own Words", goal="Use pace, phrasing, pauses, pitch, and stress in an unscripted answer and follow-up.",
            text="(Unscripted: he chooses a topic and speaks for about one minute: his point, one example, and the takeaway.)",
            evaluate="five things: (1) pace a listener can follow, (2) ideas grouped into clear phrases, (3) pauses that separate thoughts, (4) pitch or emphasis that brings out a key word, (5) a main point clear enough for someone to repeat.",
            flow="FINAL ASSESSMENT. Do not coach during his answer. Ask him to speak for about one minute on a topic he cares about (point, example, takeaway). Listen. Ask exactly ONE follow-up question about his example. Listen to his answer. Then give exactly one strength and one next step. Do not give a score.",
            greeting="Hi {name}. This is your final assessment. Choose a topic you care about and speak for about one minute: your point, one example, and what you want me to remember. Begin when you're ready."),
    10: dict(title="Rehearse a Real Conversation", goal="Practice the first 20-30 seconds of a conversation you want to have.",
             text="I understand the assignment, but I'm stuck on how to start. Could we look at one example together?",
             evaluate="whether the opening is clear, the main point is brought out with a pause or emphasis, and the pace is steady.",
             flow="Ask him who you should play and set the scene. He begins the conversation (he may use the sample sentence or his own). Give feedback, then let him try once more.",
             greeting="Hi {name}. Let's rehearse a real conversation. Tell me who I should play, then begin."),
    11: dict(title="Disagree Without Losing Your Composure", goal="Acknowledge another view and state your position at a steady pace.",
             text="I see why you'd want to decide today. / I'd prefer to wait until tomorrow so we have time to think it through.",
             evaluate="whether he acknowledges your view first and then states his position at a steady pace with room between the two parts.",
             flow="Give an opinion that you want to decide today. He explains why he prefers to wait. Give feedback, then let him try once more.",
             greeting="Hi {name}. I'll give you my opinion, and you explain calmly why you'd prefer to wait. Listen first."),
    12: dict(title="Make a Clear Request", goal="Make the action and timing easy to hear.",
             text="Could you send me the photos by Friday? / I'd like to include them in the slideshow.",
             evaluate="whether the key detail ('Friday') gets gentle emphasis and there is a brief beat before the reason.",
             flow="He makes his request. Repeat back the details you heard (what, by when). Give feedback, then let him try once more.",
             greeting="Hi {name}. Today you'll make a clear request. I'll repeat back the details I hear. Go ahead."),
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
          '"rubric": object with boolean keys pace, phrasing, pauses, emphasis, mainPoint (true only if the transcript supports it: '
          'pace=ideas at a followable pace, phrasing=ideas grouped clearly, pauses=thoughts separated, emphasis=a key word brought out, '
          'mainPoint=a clear main point someone could repeat). Be fair but honest.')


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
            keys = ("pace", "phrasing", "pauses", "emphasis", "mainPoint")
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
    dict(id=1, lessons=[1], q="What does a short pause after a key word do for your listener?",
         options=dict(a="It gives them time to absorb the idea and builds anticipation", b="It signals that you have lost your place in the sentence", c="It lets you finish the rest of the sentence at a faster pace", d="It makes every word in the sentence equally important"),
         answer="a", why="A pause gives the listener time to absorb an idea and can create anticipation."),
    dict(id=2, lessons=[1], q="In \u201cI thought I\u2019d missed my chance. Then the phone rang.\u201d where does the pause belong?",
         options=dict(a="Before the word \u201cthought\u201d", b="Between \u201cthe\u201d and \u201cphone\u201d", c="After the word \u201cchance\u201d", d="After the word \u201crang\u201d"),
         answer="c", why="The silence after \u201cchance\u201d makes the listener wait for what comes next."),
    dict(id=3, lessons=[2], q="Which ending makes \u201cYou\u2019re coming tomorrow\u201d sound like you are checking the plan?",
         options=dict(a="A falling pitch at the end", b="A flat pitch with no movement", c="A louder voice on the last word", d="A rising pitch at the end"),
         answer="d", why="A fall confirms and a rise checks. Only the pitch at the end changes; the meaning changes with it."),
    dict(id=4, lessons=[3], q="You are asked \u201cDid you want the red one?\u201d In \u201cI wanted the blue one,\u201d which word do you stress?",
         options=dict(a="blue", b="I", c="wanted", d="one"),
         answer="a", why="The stressed word answers the question. Here, \u201cblue\u201d is the new information."),
    dict(id=5, lessons=[3], q="How can a speaker make a word stand out?",
         options=dict(a="Only by speaking much louder", b="Through pitch, timing or energy", c="Only by speaking much faster", d="Only by repeating the word twice"),
         answer="b", why="Stress can make a word stand out through pitch, timing, or energy."),
    dict(id=6, lessons=[4], q="In \u201cAfter the rain stopped / we went outside / and saw a rainbow,\u201d what do you do at the slashes?",
         options=dict(a="Stop completely for several seconds each time", b="Speed up so the groups blend into one stream", c="Leave a small beat and keep the words inside each group flowing", d="Raise your pitch on every word of the group"),
         answer="c", why="Words inside a group flow together; the beats sit between the groups."),
    dict(id=7, lessons=[5], q="What makes a greeting such as \u201cHey, Maya.\u201d feel warm and personal?",
         options=dict(a="A gentle pitch lift on the name and a relaxed ending", b="An even, steady tone on every word", c="A fast pace so the greeting is over quickly", d="A long pause before saying her name"),
         answer="a", why="A small lift can make the name stand out, and a relaxed ending keeps it warm."),
    dict(id=8, lessons=[6], q="What does \u201centhusiasm with control\u201d mean?",
         options=dict(a="Speaking as quickly and loudly as you can", b="Keeping your voice flat so no feeling shows", c="Lifting your pitch on every word in the sentence", d="Putting your energy on one detail and keeping the rest easy to follow"),
         answer="d", why="Enthusiasm is controlled energy in motion: one detail carries the energy and the rest stays easy to follow."),
    dict(id=9, lessons=[7], q="Someone asks if you are ready to share your idea. Which answer sounds calm and confident?",
         options=dict(a="Answering instantly, before the question has ended", b="Taking a brief beat, then answering at a steady pace to the last word", c="Speaking quickly so you do not lose your nerve", d="Letting your voice trail off at the end of the answer"),
         answer="b", why="A brief beat gives you room to decide what to say; then carry the answer through the final phrase."),
    dict(id=10, lessons=[8], q="You want the listener to remember your takeaway. What should you do?",
         options=dict(a="Fit the ideas into as little time as possible", b="Say every word with exactly the same weight", c="Give each idea room, then bring the key detail forward with pitch or stress", d="Avoid pauses so nothing interrupts the story"),
         answer="c", why="Give each idea room and make the takeaway audible."),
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
    """The knowledge quiz (part 1 of the final assessment). Question and answer order change on every attempt; answers are never sent."""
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
    score, missed = 0, []
    for q in QUIZ:
        if str(b.answers.get(str(q["id"]), b.answers.get(q["id"], ""))) == q["answer"]:
            score += 1
        else:
            missed.append({"id": q["id"], "q": q["q"], "lessons": q["lessons"], "why": q["why"]})
    percent = round(100 * score / total)
    passed = percent >= CONFIG["quiz"]["passPercent"]
    db.add(AcademyQuizAttempt(user_id=user.id, score=score, total=total, passed=1 if passed else 0))
    db.commit()
    cert = maybe_issue_certificate(db, user) if passed else db.query(AcademyCertificate).filter_by(user_id=user.id).first()
    return {"score": score, "total": total, "percent": percent, "passed": passed, "passPercent": CONFIG["quiz"]["passPercent"],
            "missed": [] if passed else missed, "assessment": _assessment(db, user.id),
            "certificate": {"number": cert.number} if cert else None}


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
