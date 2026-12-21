"""
Voice Control AI: "How should I say this?"  (audio-only speech modelling)         routes/voice_model.py   router prefix: /voice-model

main.py:   from routes import voice_model      app.include_router(voice_model.router)
env:       ELEVENLABS_API_KEY   (text-to-speech)
           OPENAI_API_KEY       (already exists; used for the small sentence-interpretation model + free moderation)
           STRIPE_SECRET_KEY    (restricted key: Checkout Sessions = read, Subscriptions = write, Customers = read)
knowledge:  voice_playbook.md + voice_examples.json  (same folder as this file; the Voice Control book's methodology. Edit them, no code change needed)
elevenlabs key permissions: Text to Speech (required) + Voices: read (optional; lets the code replace a missing voice automatically)
voices:     voice_approved.json (optional) = {"approved": ["lily_f", "george_m", ...]}  only these voices are ever used; nothing falls back to an unapproved voice
tuning:    VM_SPEED_SCALE (multiplier on every speaking speed, default 1.0), VM_STRESS_CAPS=0 (no capitals for stress on v3), VM_TAGS=0 (no v3 emotion tag),
           VM_END_PUNCT=0 (never add a final full stop), VM_VOICE_<KEY>=<voice id> (swap one voice id without editing code, e.g. VM_VOICE_LILY_F)
streaming:  the page asks for stream=true: the server analyses the sentence, then the browser plays the recording while ElevenLabs is still generating it.
           If you use nginx add  proxy_buffering off;  for /voice-model/stream (the code also sends X-Accel-Buffering: no). VM_STREAM_SECRET (optional, signs the short-lived stream links; default CRON_SECRET)
optional:  ELEVENLABS_MODEL (default eleven_multilingual_v2), VM_USD_PER_CREDIT (default 0.0003 = $0.30 per 1,000 credits, only for the cost log),
           VM_FREE_DAILY_GENS (default 400, max free demos per day for the whole site), VM_CACHE_DIR (default ./vm_cache),
           CRON_SECRET (protects /voice-model/stats)

No Tavus, no avatar, no video, no microphone, no speech recognition. Free: 2 sentences per LOGGED-IN user (counted per account, not per browser or IP).
Paid (weekly $4.99 / monthly $9.99 via Stripe Payment Links): 1,000 characters per day, unlimited replays (replays never reach the server).
"""
import base64
import hashlib
import hmac
import html as _html
import json
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, Response, StreamingResponse
from pydantic import BaseModel
from sqlalchemy import Boolean, Column, DateTime, Float, ForeignKey, Integer, String, Text, func
from sqlalchemy.orm import Session

import models
from auth import get_current_user
from database import engine, get_db

router = APIRouter(prefix="/voice-model", tags=["voice-model"])

# ══════════════════════════════════════════════════ CONFIG ══════════════════════════════════════════════════
CONFIG = {
    "maxChars": 250,
    "freeSentences": 2,
    "dailyChars": 1000,                      # paid plans (weekly and monthly): characters of NEW audio per day (UTC)
    "rateLimit": {"count": 8, "seconds": 600},   # per IP (and per browser id): generations per window
    "freeIpUsersPerDay": 5,                  # max different accounts that may use the free sentences from one IP per day
    "freeDailyGens": int(os.getenv("VM_FREE_DAILY_GENS", "400")),   # site-wide daily cap for free demos (spending protection)
    "usdPerCredit": float(os.getenv("VM_USD_PER_CREDIT", "0.0003")),   # only for the cost log
    "interpreter": "gpt-4o-mini",
}

# Curated voices (ElevenLabs premade voices: warm, rounded, natural). Listen with /voice-model/samples (and /voice-model/benchmarks).
# Only voices listed in voice_approved.json (when that file exists) are ever used; there is no automatic switch to any other voice.
VOICES = {
    "lily_f":    {"gender": "female", "name": "Lily",    "id": "pFZP5JQG7iQjIQuC4Bku", "desc": "warm, velvety, elegant female voice (romantic, intimate, soft sophistication)"},
    "matilda_f": {"gender": "female", "name": "Matilda", "id": "XrExE9yKIg1WjnnlVkGX", "desc": "warm, professional, intelligent female voice (business, interview, negotiation)"},
    "alice_f":   {"gender": "female", "name": "Alice",   "id": "Xb7hH8MSUJpSbSDYk0k2", "desc": "clear, confident, engaging female voice (presentations, public speaking, exams)"},
    "jessica_f": {"gender": "female", "name": "Jessica", "id": "cgSgspJ2msm6clMCkdW9", "desc": "bright, warm, expressive female voice (friendly, spontaneous)"},
    "george_m":  {"gender": "male",   "name": "George",  "id": "JBFqnCBsd6RMkjVDRZzb", "desc": "warm, deep, captivating male voice (romantic, friendly, storytelling)"},
    "brian_m":   {"gender": "male",   "name": "Brian",   "id": "nPczCjzI2devNBz1zQrb", "desc": "deep, resonant, calm male voice (business, negotiation, authority)"},
    "daniel_m":  {"gender": "male",   "name": "Daniel",  "id": "onwK4e9ZLuTAKqWW03F9", "desc": "steady, articulate, authoritative male voice (presentations, public speaking, exams)"},
    "eric_m":    {"gender": "male",   "name": "Eric",    "id": "cjVigY5qzO86Huf0OWal", "desc": "smooth, trustworthy, approachable male voice (interview, friendly)"},
}

# Alternative premium voices: NOT used in production. They only appear on /voice-model/samples so they can be listened to and compared.
# To use one, add it to VOICES (and to voice_approved.json) after listening. You can also test ANY voice from the ElevenLabs Voice Library
# on the samples page with  &ids=<voice id>,<voice id>.
CANDIDATES = {
    "sarah_f":  {"gender": "female", "name": "Sarah",  "id": "EXAVITQu4vr4xnSDxMaL", "desc": "soft, warm female voice"},
    "laura_f":  {"gender": "female", "name": "Laura",  "id": "FGY2WhTYpPnrIDTdsKH5", "desc": "upbeat, expressive female voice"},
    "rachel_f": {"gender": "female", "name": "Rachel", "id": "21m00Tcm4TlvDq8ikWAM", "desc": "calm, clear female voice"},
    "bella_f":  {"gender": "female", "name": "Bella",  "id": "hpp4J3VqNfWAUOO0d1Us", "desc": "warm, bright, professional female voice"},
    "roger_m":  {"gender": "male",   "name": "Roger",  "id": "CwhRBWXzGAHq8TQ4Fs17", "desc": "laid-back, resonant male voice"},
    "chris_m":  {"gender": "male",   "name": "Chris",  "id": "iP95p4xoKVk53GoZ742B", "desc": "charming, down-to-earth male voice"},
    "will_m":   {"gender": "male",   "name": "Will",   "id": "bIHbv24MWmeRgasZH58o", "desc": "relaxed, friendly male voice"},
    "bill_m":   {"gender": "male",   "name": "Bill",   "id": "pqHfZKP75CvOlQylNhV4", "desc": "wise, mature male voice"},
}

# Communication contexts (client table). f / m = voice used when the user asks for a female / male voice.
# intensity / pitch (pitch variation) / tempo are the BASE delivery; the AI adjusts them for the exact sentence.
# speed = base speaking speed on the standard model (1.0 = normal). Slower on purpose: romantic and business were too fast.
def _c(label, delivery, intensity, tempo, pitch, tag, f, m, speed=0.90, public=True):
    return {"label": label, "delivery": delivery, "intensity": intensity, "tempo": tempo, "pitch": pitch, "tag": tag, "f": f, "m": m, "speed": speed, "public": public}


CONTEXTS = {
    "business":     _c("Business meeting",      "Calm, confident, intelligent",       0.45, "medium", 0.30, "[calmly]",      "matilda_f", "brian_m",  speed=0.88),
    "presentation": _c("Executive presentation", "Authoritative, charismatic, engaging", 0.60, "medium", 0.55, "[confidently]", "alice_f",   "daniel_m", speed=0.90),
    "interview":    _c("Job interview",         "Competent, approachable, assured",   0.50, "medium", 0.45, "[warmly]",      "matilda_f", "eric_m",   speed=0.90),
    "romantic":     _c("Romantic date",         "Warm, intimate, attractive, relaxed", 0.30, "slow",   0.40, "[softly]",      "lily_f",    "george_m", speed=0.85),
    "negotiation":  _c("Negotiation",           "Composed, persuasive, controlled",   0.30, "slow",   0.25, "[calmly]",      "matilda_f", "brian_m",  speed=0.87),
    "friendly":     _c("Friendly conversation", "Natural, spontaneous, expressive",   0.60, "medium", 0.65, "[warmly]",      "jessica_f", "george_m", speed=0.95),
    "ielts":        _c("IELTS speaking",        "Fluent, articulate, conversational", 0.50, "medium", 0.50, "[calmly]",      "alice_f",   "daniel_m", speed=0.92),
    "public":       _c("Public speaking",       "Inspiring, dynamic, compelling",     0.70, "medium", 0.70, "[confidently]", "alice_f",   "daniel_m", speed=0.92),
    "general":      _c("Natural conversation",  "Natural, confident, conversational", 0.45, "medium", 0.40, "[calmly]",      "matilda_f", "eric_m",   speed=0.90, public=False),
}

# Reference performances (client benchmarks). The intelligence must reproduce these principles on unfamiliar sentences.
BENCHMARKS = [
    {"context": "romantic", "text": "I was hoping to see you again tonight.", "reference": "I was… HOPING to see you again toNIGHT. ↘",
     "brief": "Soft, warm, velvety, intimate, unhurried; one subtle pause; gentle falling ending."},
    {"context": "business", "text": "I have an idea to get us back on track.", "reference": "I have an IDEA… to get us back on TRACK. ↘",
     "brief": "Measured, composed, confident, authoritative; a deliberate pause after idea; decisive falling ending."},
]

# Voice Control book knowledge base (playbook + annotated examples), loaded from files next to this module.
PLAYBOOK_PATH = os.getenv("VM_PLAYBOOK", str(Path(__file__).resolve().parent / "voice_playbook.md"))
EXAMPLES_PATH = os.getenv("VM_EXAMPLES", str(Path(__file__).resolve().parent / "voice_examples.json"))

CACHE_DIR = os.getenv("VM_CACHE_DIR", "vm_cache")
APPROVED_PATH = os.getenv("VM_APPROVED", str(Path(__file__).resolve().parent / "voice_approved.json"))


# ══════════════════════════════════════════════════ TABLES ══════════════════════════════════════════════════
class VmGen(models.Base):
    """One row per generation request that reached the server (free or member). This is also the cost log."""
    __tablename__ = "vm_gen"
    id = Column(Integer, primary_key=True)
    kind = Column(String, index=True)                     # free | member
    user_id = Column(Integer, ForeignKey("users.id"), nullable=True, index=True)
    ip = Column(String, index=True)
    anon = Column(String, index=True)
    text_hash = Column(String, index=True)
    chars = Column(Integer, default=0)                    # characters of the user's sentence
    counted_chars = Column(Integer, default=0)            # characters charged to the daily allowance
    voice = Column(String)
    model = Column(String)
    cached = Column(Boolean, default=False)               # True = audio file already existed, no ElevenLabs call
    credits = Column(Float, default=0)                    # ElevenLabs credits actually used (0 when cached)
    llm_tokens = Column(Integer, default=0)
    cost_usd = Column(Float, default=0)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)


class VmSub(models.Base):
    __tablename__ = "vm_sub"
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, unique=True)
    customer_id = Column(String)
    sub_id = Column(String, index=True)
    plan = Column(String)                                 # weekly | monthly
    status = Column(String)                               # active | trialing | past_due | canceled ...
    period_end = Column(DateTime(timezone=True))
    cancel_at_period_end = Column(Boolean, default=False)
    checked_at = Column(DateTime(timezone=True))


class VmPref(models.Base):
    """Remembers each user's last voice choice (auto | female | male)."""
    __tablename__ = "vm_pref"
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, unique=True)
    voice = Column(String, default="auto")


for _t in (VmGen.__table__, VmSub.__table__, VmPref.__table__):
    _t.create(bind=engine, checkfirst=True)


# ══════════════════════════════════════════════════ HELPERS ═════════════════════════════════════════════════
def _now():
    return datetime.now(timezone.utc)


def _aware(dt):
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _err(status, code):
    raise HTTPException(status_code=status, detail=code)


def _ip(request: Request):
    fwd = request.headers.get("x-forwarded-for")
    return (fwd.split(",")[0].strip() if fwd else (request.client.host if request.client else "")) or "?"


def _clean(sentence):
    s = " ".join(str(sentence or "").split())
    if not s:
        _err(400, "empty")
    if len(s) > CONFIG["maxChars"]:
        _err(400, "too_long")
    return s


def _hash(text):
    return hashlib.sha256(text.lower().encode()).hexdigest()[:32]


_rate = {}
_rate_lock = threading.Lock()


def _rate_ok(key):
    """In-memory sliding window (per process). Protects ElevenLabs from bursts of requests."""
    now, win = time.time(), CONFIG["rateLimit"]["seconds"]
    with _rate_lock:
        hits = [t for t in _rate.get(key, []) if now - t < win]
        if len(hits) >= CONFIG["rateLimit"]["count"]:
            _rate[key] = hits
            return False
        hits.append(now)
        _rate[key] = hits
        return True


_http = {"c": None}


def _client():
    """One shared HTTP client: connections to OpenAI and ElevenLabs are kept open and reused (saves the TLS handshake on every request)."""
    if _http["c"] is None:
        _http["c"] = httpx.Client(timeout=45)
    return _http["c"]


def _moderated_ok(text):
    """OpenAI moderation is free. Fails open so a network error never blocks a real user."""
    k = os.getenv("OPENAI_API_KEY")
    if not k:
        return True
    try:
        r = _client().post("https://api.openai.com/v1/moderations", headers={"Authorization": f"Bearer {k}"},
                           json={"model": "omni-moderation-latest", "input": text}, timeout=8)
        if r.status_code >= 300:
            return True
        cat = r.json()["results"][0].get("categories", {})
        return not (cat.get("sexual/minors") or cat.get("hate") or cat.get("harassment/threatening")
                    or cat.get("violence/graphic") or cat.get("self-harm/instructions"))
    except Exception:
        return True


# ═════════════════════════════════════ KNOWLEDGE BASE (the Voice Control book) ═════════════════════════════════════
_kb = {"sig": "unset", "playbook": "", "examples": [], "ver": "0"}
_STOP = set("the a an and or to of in on at for with is are was were be i you it this that my your we our me us".split())


def _knowledge():
    """Loads voice_playbook.md and voice_examples.json; reloads automatically when either file changes."""
    try:
        sig = (os.path.getmtime(PLAYBOOK_PATH), os.path.getmtime(EXAMPLES_PATH))
    except OSError:
        sig = None
    if sig != _kb["sig"]:
        pb, ex = "", []
        try:
            pb = Path(PLAYBOOK_PATH).read_text(encoding="utf-8")
        except Exception as e:
            print(f"[voice-model] playbook not loaded: {e}")
        try:
            ex = json.loads(Path(EXAMPLES_PATH).read_text(encoding="utf-8"))
        except Exception as e:
            print(f"[voice-model] examples not loaded: {e}")
        _kb.update(sig=sig, playbook=pb, examples=ex if isinstance(ex, list) else [], ver=_hash(pb + json.dumps(ex))[:8])
    return _kb


def _wordset(s):
    return {w for w in re.findall(r"[a-z']+", str(s).lower()) if w not in _STOP}


def _pick_examples(text, ctx):
    """Retrieval: only the most relevant annotated examples. Forced context -> 4 from it. Auto -> the best match from every context."""
    ex = _knowledge()["examples"]
    tw = _wordset(text)

    def score(e):
        return len(tw & _wordset(e.get("sentence", "")))

    if ctx in CONTEXTS:
        pool = sorted((e for e in ex if e.get("context") == ctx), key=lambda e: -score(e))
        return pool[:4]
    out = []
    for c in CONTEXTS:
        pool = sorted((e for e in ex if e.get("context") == c), key=lambda e: -score(e))
        out += pool[:1]
    return out


def _fmt_example(e):
    j = lambda v: ", ".join(v) if isinstance(v, list) and v else "none"
    return (f'- "{e.get("sentence")}" -> context: {e.get("context")}; intention: {e.get("intention")}; tone: {e.get("tone")}; tempo: {e.get("tempo")}; '
            f'stress: {j(e.get("stress"))}; pause after: {j(e.get("pauses"))}; ending: {e.get("ending")}; performance: {e.get("performance")}')


# ═════════════════════════════════════ APPROVED VOICES ═════════════════════════════════════
def _approved():
    """Voice keys that may be used. voice_approved.json = {"approved": ["lily_f", ...]}; without the file every voice in VOICES is approved."""
    try:
        data = json.loads(Path(APPROVED_PATH).read_text(encoding="utf-8"))
        keys = [k for k in (data.get("approved") or []) if k in VOICES]
        return keys or list(VOICES)
    except Exception:
        return list(VOICES)


def _voice_id(key):
    return os.getenv("VM_VOICE_" + key.upper()) or VOICES[key]["id"]


def _choose_voice(voice, vc, ctxkey):
    """Always returns an approved voice of the requested gender (the context's own pick when the AI's choice does not fit)."""
    ok = _approved()
    voice = voice if voice in ok else None
    want = vc if vc in ("female", "male") else (VOICES[voice]["gender"] if voice else "female")
    if voice and VOICES[voice]["gender"] == want:
        return voice
    p = CONTEXTS[ctxkey]
    pref = p["f"] if want == "female" else p["m"]
    if pref in ok:
        return pref
    same = [k for k in ok if VOICES[k]["gender"] == want]
    return same[0] if same else ok[0]


# ═════════════════════════════════════ INTERPRETATION LAYER (small model + book knowledge) ═════════════════════════════════════
def _static_prompt():
    """The fixed part of the prompt (playbook, contexts, voices, rules, output format). It is identical on every request and comes FIRST,
    so OpenAI's automatic prompt caching can reuse it (faster and cheaper). Only the short part after it changes per sentence."""
    kb = _knowledge()
    ctxlist = "\n".join(f'- "{k}" ({v["label"]}): desired vocal impression = {v["delivery"]}' for k, v in CONTEXTS.items() if v["public"])
    voices = "\n".join(f'- {k}: {VOICES[k]["desc"]}' for k in _approved())
    return f"""You are the speech-modelling intelligence of Voice Control AI. You apply the Voice Control Method of Sevil Velsha
(her book "Voice Control") to decide HOW a sentence should be delivered. You do not just read words: you direct a performance.

KNOWLEDGE BASE (apply these principles):
{kb["playbook"]}

COMMUNICATION CONTEXTS (choose one and follow its desired vocal impression):
{ctxlist}
- "general": use when the context is unclear: natural, confident, conversational.

VOICES:
{voices}

HOW TO DECIDE
1. Analyse the vocabulary, the meaning, the emotional intention and the likely situation.
2. Every delivery decision depends on the communicative intention, the semantic structure and the emotional expression. Sentence length alone never decides anything.
3. Pauses: decide how many (0 to 3) and how long. A pause is right when it enhances communication: at a thought-group boundary or just before the key idea. Length: "short" about 0.3 s, "medium" about 0.5 s, "long" about 0.8 s. An intimate or soft delivery uses subtle pauses; an authoritative one uses deliberate pauses.
4. Logical stress: choose the words (0 to 4) that carry the intention.
5. Ending: a confident statement or an intimate statement ends falling; use rising only for a genuine question or a playful tease.
6. Tempo, energy and pitch variation follow the emotion and the context.
7. The sentence is always spoken as ONE continuous utterance. Never split it into fragments, never add or remove a word, never add commas, dashes or ellipses.

Return ONLY valid JSON:
{{
 "context": one of {json.dumps([k for k, v in CONTEXTS.items() if v["public"]] + ["general"])},
 "intention": "what the speaker wants to achieve (3-6 words)",
 "emotion": "one or two words",
 "voice": one of {json.dumps(_approved())},
 "intensity": number 0.0-1.0 (vocal energy: 0 = very calm, 1 = very expressive),
 "tempo": "slow" | "medium" | "fast",
 "pitch_variation": number 0.0-1.0 (0 = flat and controlled, 1 = very melodic),
 "stress": [ the exact words (as typed) that carry the logical stress ],
 "pauses": [ {{"after_word": the exact word (as typed) after which to pause, "length": "short" | "medium" | "long"}} ],
 "ending": "falling" | "rising" | "level",
 "tag": a 1-3 word delivery tag in square brackets for an expressive model, e.g. "[softly]" "[warmly]" "[calmly]" "[confidently]" "[firmly]"
}}"""


def _dynamic_prompt(text, ctx, vc):
    ctxrule = f'The context is FIXED by the user: "{ctx}". Use it.' if ctx in CONTEXTS else 'If the context is unclear, use "general".'
    voicerule = {"female": "The speaker is FEMALE: choose only a female voice. Ideal character: warm, soft, expressive, feminine, natural, emotionally engaging.",
                 "male": "The speaker is MALE: choose only a male voice. Ideal character: deep, soft, warm, confident, masculine, natural, intimate."}.get(vc, "Choose the voice that best fits the context and emotion.")
    voicerule += "\nThe voice is the speaker's own voice (the listener may be anyone); never switch the gender the user chose."
    examples = "\n".join(_fmt_example(e) for e in _pick_examples(text, ctx))
    return f"""{ctxrule}
{voicerule}

ANNOTATED EXAMPLES (CAPITALS = logical stress, … = pause, ↘ falling ending, ↗ rising ending):
{examples}

Sentence: {json.dumps(text)}"""


def _fallback(ctx, vc):
    key = ctx if ctx in CONTEXTS else "general"
    p = CONTEXTS[key]
    return {"context": key, "intention": "be understood", "emotion": "confident", "voice": p["m"] if vc == "male" else p["f"],
            "intensity": p["intensity"], "tempo": p["tempo"], "pitch_variation": p["pitch"], "stress": [], "pauses": [],
            "ending": "falling", "tag": p["tag"], "performance": ""}


def _num(d, k, default):
    try:
        return max(0.0, min(1.0, float(d.get(k, default))))
    except Exception:
        return default


def _nw(w):
    return re.sub(r"[^a-z0-9']", "", str(w).lower())


def _find_word(words, token, start=0):
    """Index of the word the model named (it may also send an index). Returns None if it is not in the sentence."""
    if isinstance(token, int) and not isinstance(token, bool):
        return token if 0 <= token < len(words) else None
    n = _nw(str(token).split()[0]) if str(token).split() else ""
    if not n:
        return None
    if n.isdigit() and len(n) <= 2 and int(n) < len(words) and _nw(words[int(n)]) != n:
        return int(n)
    norm = [_nw(w) for w in words]
    for i in list(range(start, len(norm))) + list(range(0, start)):
        if norm[i] == n:
            return i
    return None


def _perf(words, d):
    pa = {q["after_word"] for q in d.get("pauses", [])}
    out = [(w.upper() if i in d.get("stress", []) else w) + ("…" if i in pa else "") for i, w in enumerate(words)]
    return " ".join(out) + {"falling": " ↘", "rising": " ↗"}.get(d.get("ending"), "")


def _finish(d, ctx, vc, text=""):
    """Validates the model's answer (sane values, words that exist in the sentence) and blends it with the context profile.
    Pauses and stress are NOT limited by sentence length: the intelligence decides them from intention and meaning."""
    key = ctx if ctx in CONTEXTS else (d.get("context") if d.get("context") in CONTEXTS else "general")
    p = CONTEXTS[key]
    d["context"] = key
    d["voice"] = _choose_voice(d.get("voice"), vc, key)
    d["intensity"] = round(0.5 * p["intensity"] + 0.5 * _num(d, "intensity", p["intensity"]), 2)
    d["pitch_variation"] = round(0.5 * p["pitch"] + 0.5 * _num(d, "pitch_variation", p["pitch"]), 2)
    if d.get("tempo") not in ("slow", "medium", "fast"):
        d["tempo"] = p["tempo"]
    tag = str(d.get("tag") or p["tag"])
    d["tag"] = tag if tag.startswith("[") and tag.endswith("]") and len(tag) <= 24 else p["tag"]
    words = text.split(" ") if text else []
    st = []
    for x in (d.get("stress") or [])[:6]:
        for tok in ([x] if isinstance(x, int) else str(x).split()):      # a phrase stresses each of its words
            try:
                i = _find_word(words, tok)
            except Exception:
                i = None
            if i is not None and i not in st:
                st.append(i)
    d["stress"] = st[:4]
    ps = []
    for q in (d.get("pauses") or [])[:4]:
        try:
            i = _find_word(words, q.get("after_word"))
        except Exception:
            i = None
        if i is not None and i < len(words) - 1 and all(i != x["after_word"] for x in ps):      # a pause after the last word means nothing
            ps.append({"after_word": i, "length": q.get("length") if q.get("length") in ("short", "medium", "long") else "medium"})
    d["pauses"] = ps[:3]
    if d.get("ending") not in ("falling", "rising", "level"):
        d["ending"] = "falling"
    d["performance"] = _perf(words, d)          # readable score of the plan, built here (the model does not have to write it: shorter, faster answer)
    return d


def _interpret(text, ctx="auto", vc="auto"):
    """Returns (interpretation dict, tokens used). Interpretations are cached on disk by sentence + context + voice + knowledge-base version."""
    kb = _knowledge()
    path = os.path.join(CACHE_DIR, "i5_" + _hash(f"{kb['ver']}|{','.join(_approved())}|{text}|{ctx}|{vc}") + ".json")
    try:
        if os.path.exists(path):
            with open(path) as f:
                return json.load(f), 0
    except Exception:
        pass
    key = os.getenv("OPENAI_API_KEY")
    if not key:
        return _finish(_fallback(ctx, vc), ctx, vc, text), 0
    try:
        body = {"model": CONFIG["interpreter"], "temperature": 0.3, "max_tokens": 260, "response_format": {"type": "json_object"},
                "messages": [{"role": "system", "content": _static_prompt()}, {"role": "user", "content": _dynamic_prompt(text, ctx, vc)}]}
        r = _client().post("https://api.openai.com/v1/chat/completions", headers={"Authorization": f"Bearer {key}"}, json=body, timeout=25)
        if r.status_code >= 300:
            print(f"[voice-model] interpret http {r.status_code}")
            return _finish(_fallback(ctx, vc), ctx, vc, text), 0
        j = r.json()
        d = _finish(json.loads(j["choices"][0]["message"]["content"]), ctx, vc, text)
        tokens = int((j.get("usage") or {}).get("total_tokens", 0))
        try:
            os.makedirs(CACHE_DIR, exist_ok=True)
            with open(path, "w") as f:
                json.dump(d, f)
        except Exception:
            pass
        return d, tokens
    except Exception as e:
        print(f"[voice-model] interpret failed: {e}")
        return _finish(_fallback(ctx, vc), ctx, vc, text), 0


# ═════════════════════════════════════ PLAN -> ELEVENLABS ═════════════════════════════════════
# What the speech model can be told, by parameter:
#   DIRECT        voice, speaking speed (standard model), stability, expressiveness (style), similarity
#   INDIRECT      pauses (<break> on the standard model, "..." on v3), logical stress (CAPITALS on v3 only), emotion (one delivery tag on v3),
#                 ending intonation (a final full stop on a statement that has none, steady settings, calm/firm tag), pitch variation and
#                 vocal energy (through stability and style)
#   NOT RELIABLE  exact pitch contour, exact rising/falling movement, which syllable carries the stress
def _shape(text, interp, model):
    """Turns the interpretation into (text for ElevenLabs, voice_settings). The sentence goes out as ONE request and the WORDS never change."""
    words = text.split(" ")
    v3 = model.startswith("eleven_v3")
    secs = {"short": 0.3, "medium": 0.5, "long": 0.8}
    pause = {}
    for q in (interp.get("pauses") or [])[:3]:
        try:
            i = int(q.get("after_word"))
        except Exception:
            continue
        if 0 <= i < len(words) - 1:
            pause[i] = secs.get(q.get("length"), 0.5)
    stress = {i for i in (interp.get("stress") or []) if isinstance(i, int) and 0 <= i < len(words)}
    caps = v3 and os.getenv("VM_STRESS_CAPS", "1") != "0"
    out = []
    for i, w in enumerate(words):
        out.append(w.upper() if (caps and i in stress and len(w.strip(".,!?;:'\"")) > 1) else w)
        if i in pause:
            if v3:
                if not w.rstrip().endswith((",", ".", "…", "!", "?", ";", ":")):
                    out[-1] = out[-1] + "..."          # v3 pause
            else:
                out.append(f'<break time="{pause[i]:.1f}s" />')
    shaped = " ".join(out)
    if os.getenv("VM_END_PUNCT", "1") != "0" and interp.get("ending") in ("falling", "level") and shaped and shaped[-1] not in ".!?…":
        shaped += "."          # a statement with no final punctuation: a full stop lets the voice land (punctuation only, no word changes)
    if v3 and os.getenv("VM_TAGS", "1") != "0":
        shaped = f"{interp.get('tag', '[calmly]')} {shaped}"
    inten = float(interp.get("intensity", 0.45))
    pitch = float(interp.get("pitch_variation", 0.45))
    stability = round(max(0.3, min(0.85, 0.80 - 0.45 * inten - 0.2 * (pitch - 0.5))), 2)
    if v3:
        mix = (inten + pitch) / 2
        stability = 0.0 if mix > 0.66 else 0.5 if mix > 0.2 else 1.0     # v3 accepts 0.0 (creative) / 0.5 (natural) / 1.0 (robust)
    settings = {"stability": stability, "similarity_boost": 0.8, "style": round(0.10 + 0.45 * inten, 2), "use_speaker_boost": True}
    if not v3:
        base = CONTEXTS.get(interp.get("context"), CONTEXTS["general"])["speed"]
        adj = {"slow": -0.03, "fast": 0.04}.get(interp.get("tempo"), 0.0)
        try:
            scale = float(os.getenv("VM_SPEED_SCALE", "1.0"))
        except ValueError:
            scale = 1.0
        settings["speed"] = round(max(0.7, min(1.2, (base + adj) * scale)), 2)
    return shaped, settings


# ═════════════════════════════════════ ELEVENLABS ═════════════════════════════════════
class _VoiceMissing(RuntimeError):
    pass


def _audio_path(shaped, voice, model, settings):
    return os.path.join(CACHE_DIR, "a_" + _hash(json.dumps([shaped, voice, model, settings], sort_keys=True)) + ".mp3")


def _tts(shaped, voice, model, settings):
    """One ElevenLabs request for the whole utterance (cached on disk). Returns (mp3, cached, credits)."""
    key = os.getenv("ELEVENLABS_API_KEY")
    if not key:
        raise RuntimeError("ELEVENLABS_API_KEY missing")
    path = _audio_path(shaped, voice, model, settings)
    if os.path.exists(path):
        with open(path, "rb") as f:
            return f.read(), True, 0.0
    print(f"[voice-model] ElevenLabs request: model={model} voice={voice} settings={json.dumps(settings)} text={json.dumps(shaped, ensure_ascii=False)}")
    r = _client().post(f"https://api.elevenlabs.io/v1/text-to-speech/{voice}", params={"output_format": "mp3_44100_128"},
                       headers={"xi-api-key": key, "Content-Type": "application/json", "Accept": "audio/mpeg"},
                       json={"text": shaped, "model_id": model, "voice_settings": settings}, timeout=45)
    if r.status_code in (400, 404) and "voice" in r.text.lower():
        raise _VoiceMissing(f"elevenlabs {r.status_code}: {r.text[:200]}")
    if r.status_code >= 300 or not r.content:
        raise RuntimeError(f"elevenlabs {r.status_code}: {r.text[:300]}")
    try:
        credits = float(r.headers.get("character-cost") or len(shaped))
    except Exception:
        credits = float(len(shaped))
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        with open(path + ".tmp", "wb") as f:
            f.write(r.content)
        os.replace(path + ".tmp", path)
    except Exception as e:
        print(f"[voice-model] cache write: {e}")
    return r.content, False, credits


def _model():
    return os.getenv("ELEVENLABS_MODEL", "eleven_multilingual_v2")


def _synthesize(text, interp, model=None):
    """Speaks the plan with the chosen (approved) voice. Only if that voice id is rejected by ElevenLabs does it try ANOTHER APPROVED voice
    of the same gender; it never uses a voice that is not approved."""
    model = model or _model()
    gender = VOICES[interp["voice"]]["gender"]
    ok = _approved()
    order = [interp["voice"]] + [k for k in ok if k != interp["voice"] and VOICES[k]["gender"] == gender][:2]
    shaped, settings = _shape(text, interp, model)
    last = ""
    for vk in order:
        try:
            audio, cached, credits = _tts(shaped, _voice_id(vk), model, settings)
            return audio, cached, credits, model
        except _VoiceMissing as e:
            last = f"voice {vk}: {e}"
            print(f"[voice-model] {last}")
    raise RuntimeError(last or "no approved voice available")


def _prepare(text, ctx, vc, check):
    """moderation (parallel) + analysis. Returns (interpretation, tokens, analysis ms)."""
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=1) as ex:
        fut = ex.submit(_moderated_ok, text) if check else None          # runs at the same time as the analysis
        interp, tokens = _interpret(text, ctx, vc)
        if fut is not None and not fut.result():
            _err(400, "not_allowed")
    return interp, tokens, round((time.time() - t0) * 1000)


def _produce(text, ctx="auto", vc="auto", check=False):
    """moderation (parallel) + interpret + synthesize. Returns (mp3, info); info has the cost fields and the time of each stage."""
    t0 = time.time()
    interp, tokens, _a = _prepare(text, ctx, vc, check)
    t1 = time.time()
    audio, cached, credits, model = _synthesize(text, interp)
    t2 = time.time()
    cost = credits * CONFIG["usdPerCredit"] + tokens * 0.0000004   # gpt-4o-mini ≈ $0.15/M in, $0.60/M out
    timing = {"analysisMs": round((t1 - t0) * 1000), "speechMs": round((t2 - t1) * 1000), "totalMs": round((t2 - t0) * 1000)}
    print(f"[voice-model] timing analysis={timing['analysisMs']}ms speech={timing['speechMs']}ms total={timing['totalMs']}ms "
          f"audio_cache={'hit' if cached else 'miss'} analysis_tokens={tokens} model={model}")
    return audio, {"voice": interp["voice"], "model": model, "cached": cached, "credits": credits, "tokens": tokens,
                   "cost": round(cost, 6), "emotion": interp.get("emotion"), "intention": interp.get("intention"),
                   "context": CONTEXTS[interp["context"]]["label"], "plan": interp, "timing": timing}


# ═════════════════════════════ STREAMING (playback starts while ElevenLabs is still generating) ═════════════════════════════
STREAM_TTL = 600


def _sign_key():
    return (os.getenv("VM_STREAM_SECRET") or os.getenv("CRON_SECRET") or os.getenv("OPENAI_API_KEY") or "vm-stream").encode()


def _sign(req):
    body = base64.urlsafe_b64encode(json.dumps(req, separators=(",", ":")).encode()).decode().rstrip("=")
    return body + "." + hmac.new(_sign_key(), body.encode(), hashlib.sha256).hexdigest()[:32]


def _unsign(tok):
    try:
        body, mac = tok.rsplit(".", 1)
        if not hmac.compare_digest(mac, hmac.new(_sign_key(), body.encode(), hashlib.sha256).hexdigest()[:32]):
            return None
        req = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
        return req if req.get("exp", 0) > time.time() else None
    except Exception:
        return None


def _plan_stream(text, ctx, vc, check):
    """Analysis only (moderation in parallel). Returns (stream request, mp3 or None, info). If the recording already exists it is returned at once."""
    interp, tokens, a_ms = _prepare(text, ctx, vc, check)
    model = _model()
    shaped, settings = _shape(text, interp, model)
    vid = _voice_id(interp["voice"])
    path = _audio_path(shaped, vid, model, settings)
    info = {"voice": interp["voice"], "model": model, "cached": False, "credits": float(len(shaped)), "tokens": tokens,
            "cost": round(len(shaped) * CONFIG["usdPerCredit"] + tokens * 0.0000004, 6), "emotion": interp.get("emotion"), "intention": interp.get("intention"),
            "context": CONTEXTS[interp["context"]]["label"], "plan": interp, "timing": {"analysisMs": a_ms}}
    print(f"[voice-model] timing analysis={a_ms}ms (stream) analysis_tokens={tokens} model={model}")
    if os.path.exists(path):
        with open(path, "rb") as f:
            info.update(cached=True, credits=0.0, cost=round(tokens * 0.0000004, 6))
            return None, f.read(), info
    req = {"text": shaped, "voice": vid, "model": model, "settings": settings, "exp": int(time.time()) + STREAM_TTL}
    return req, None, info


def _stream_payload(req, gen_id, info, **extra):
    req = dict(req, g=gen_id)
    return dict({"stream": "/voice-model/stream?t=" + _sign(req), "mime": "audio/mpeg", "emotion": info.get("emotion"), "context": info.get("context"),
                 "timing": info.get("timing")}, **extra)


def _opts(context, voice):
    c = str(context or "auto").lower()
    v = str(voice or "auto").lower()
    return (c if (c in CONTEXTS and CONTEXTS[c]["public"]) else "auto"), (v if v in ("female", "male") else "auto")


def _remember_voice(db, user, vc):
    """Keeps the user's last voice choice (auto / female / male) so the page can preselect it next time."""
    try:
        row = db.query(VmPref).filter(VmPref.user_id == user.id).first()
        if not row:
            db.add(VmPref(user_id=user.id, voice=vc))
        elif row.voice != vc:
            row.voice = vc
        db.commit()
    except Exception as e:
        db.rollback()
        print(f"[voice-model] pref: {e}")


def _payload(audio, info, **extra):
    return dict({"audio": base64.b64encode(audio).decode(), "mime": "audio/mpeg", "emotion": info.get("emotion"), "context": info.get("context"), "timing": info.get("timing")}, **extra)


# ═══════════════════════════════════════ FREE (2 sentences per logged-in account) ═══════════════════════════════════════
class FreeIn(BaseModel):
    sentence: str
    context: Optional[str] = "auto"
    voice: Optional[str] = "auto"
    stream: Optional[bool] = False


def _free_used(db, user):
    return {r[0] for r in db.query(VmGen.text_hash).filter(VmGen.kind == "free", VmGen.user_id == user.id).all()}


@router.post("/free")
def free(b: FreeIn, request: Request, user=Depends(get_current_user), db: Session = Depends(get_db)):
    text = _clean(b.sentence)
    ctx, vc = _opts(b.context, b.voice)
    ip = _ip(request)
    if not _rate_ok(f"user:{user.id}") or not _rate_ok("ip:" + ip):
        _err(429, "rate_limited")
    h = _hash(f"{text}|{ctx}|{vc}")
    used = _free_used(db, user)
    if h not in used and len(used) >= CONFIG["freeSentences"]:
        _err(402, "free_used")
    today = _now().replace(hour=0, minute=0, second=0, microsecond=0)
    if h not in used:
        others = db.query(func.count(func.distinct(VmGen.user_id))).filter(
            VmGen.kind == "free", VmGen.ip == ip, VmGen.created_at >= today, VmGen.user_id != user.id).scalar() or 0
        if others >= CONFIG["freeIpUsersPerDay"]:
            _err(429, "ip_limit")
    if (db.query(func.count(VmGen.id)).filter(VmGen.kind == "free", VmGen.created_at >= today).scalar() or 0) >= CONFIG["freeDailyGens"]:
        _err(503, "busy")
    req = None
    try:
        if b.stream:
            req, audio, info = _plan_stream(text, ctx, vc, check=(h not in used))
        else:
            audio, info = _produce(text, ctx, vc, check=(h not in used))
    except HTTPException:
        raise
    except Exception as e:
        print(f"[voice-model] free failed: {e}")
        _err(502, "unavailable")            # nothing is counted when generation fails
    row = VmGen(kind="free", user_id=user.id, ip=ip, text_hash=h, chars=len(text), counted_chars=0, voice=info["voice"], model=info["model"],
                cached=info["cached"], credits=info["credits"], llm_tokens=info["tokens"], cost_usd=info["cost"])
    db.add(row)
    db.commit()
    _remember_voice(db, user, vc)
    left = max(0, CONFIG["freeSentences"] - len(used | {h}))
    if req:
        return _stream_payload(req, row.id, info, left=left)
    return _payload(audio, info, left=left)


# ═════════════════════════════════════════════ STRIPE (REST) ═════════════════════════════════════════════════
def _stripe(method, path, data=None, params=None):
    key = os.getenv("STRIPE_SECRET_KEY")
    if not key:
        raise RuntimeError("STRIPE_SECRET_KEY missing")
    with httpx.Client(timeout=20) as c:
        r = c.request(method, "https://api.stripe.com/v1" + path, auth=(key, ""), data=data, params=params)
    if r.status_code >= 300:
        raise RuntimeError(f"stripe {r.status_code}: {r.text[:300]}")
    return r.json()


def _sub_fields(s):
    item = ((s.get("items") or {}).get("data") or [{}])[0]
    interval = ((item.get("price") or item.get("plan") or {}).get("recurring") or {}).get("interval") or (s.get("plan") or {}).get("interval")
    end = s.get("current_period_end") or item.get("current_period_end")
    return {
        "sub_id": s.get("id"), "customer_id": s.get("customer"), "status": s.get("status"),
        "plan": "weekly" if interval == "week" else "monthly",
        "period_end": datetime.fromtimestamp(end, tz=timezone.utc) if end else None,
        "cancel_at_period_end": bool(s.get("cancel_at_period_end")),
    }


def _save_sub(db, user, s):
    row = db.query(VmSub).filter(VmSub.user_id == user.id).first()
    if not row:
        row = VmSub(user_id=user.id)
        db.add(row)
    for k, v in _sub_fields(s).items():
        setattr(row, k, v)
    row.checked_at = _now()
    db.commit()
    return row


def _active(row):
    if not row or row.status not in ("active", "trialing"):
        return False
    pe = _aware(row.period_end)
    return not (pe and pe < _now() - timedelta(hours=1))      # safety net if a refresh was missed


def _refresh(db, row, force=False):
    """Asks Stripe for the current state at most every 10 minutes (cancellations, failed payments, renewals)."""
    if not row or not row.sub_id:
        return row
    ck = _aware(row.checked_at)
    if not force and ck and (_now() - ck) < timedelta(minutes=10):
        return row
    try:
        s = _stripe("GET", f"/subscriptions/{row.sub_id}")
        for k, v in _sub_fields(s).items():
            setattr(row, k, v)
        row.checked_at = _now()
        db.commit()
    except Exception as e:
        print(f"[voice-model] stripe refresh: {e}")
    return row


def _used_today(db, user):
    today = _now().replace(hour=0, minute=0, second=0, microsecond=0)
    return int(db.query(func.coalesce(func.sum(VmGen.counted_chars), 0)).filter(
        VmGen.kind == "member", VmGen.user_id == user.id, VmGen.created_at >= today).scalar() or 0)


def _voice_pref(db, user):
    row = db.query(VmPref).filter(VmPref.user_id == user.id).first()
    return row.voice if row and row.voice in ("female", "male") else "auto"


def _free_left(db, user):
    return max(0, CONFIG["freeSentences"] - len(_free_used(db, user)))


def _me(db, user):
    row = _refresh(db, db.query(VmSub).filter(VmSub.user_id == user.id).first())
    act = _active(row)
    tomorrow = (_now() + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return {
        "userId": user.id, "email": user.email, "name": user.name, "subscribed": act,
        "plan": row.plan if row else None, "status": row.status if row else None,
        "renewsAt": int(_aware(row.period_end).timestamp() * 1000) if row and row.period_end else None,
        "cancelAtPeriodEnd": bool(row.cancel_at_period_end) if row else False,
        "usedToday": _used_today(db, user), "dailyLimit": CONFIG["dailyChars"], "resetsAt": int(tomorrow.timestamp() * 1000),
        "maxChars": CONFIG["maxChars"], "freeLeft": _free_left(db, user), "voicePref": _voice_pref(db, user),
    }


@router.get("/me")
def me(user=Depends(get_current_user), db: Session = Depends(get_db)):
    return _me(db, user)


class ClaimIn(BaseModel):
    sessionId: str


@router.post("/claim")
def claim(b: ClaimIn, user=Depends(get_current_user), db: Session = Depends(get_db)):
    """Called when Stripe sends the customer back to the page with ?session_id=... (Payment Link redirect)."""
    try:
        cs = _stripe("GET", f"/checkout/sessions/{b.sessionId}")
        if cs.get("status") != "complete" or not cs.get("subscription"):
            _err(402, "not_paid")
        same_user = str(cs.get("client_reference_id") or "") == str(user.id)
        email = ((cs.get("customer_details") or {}).get("email") or cs.get("customer_email") or "").lower()
        if not same_user and email != (user.email or "").lower():
            _err(403, "not_yours")
        sub = cs["subscription"]
        s = _stripe("GET", f"/subscriptions/{sub if isinstance(sub, str) else sub['id']}")
        _save_sub(db, user, s)
    except HTTPException:
        raise
    except Exception as e:
        print(f"[voice-model] claim failed: {e}")
        _err(502, "stripe_unavailable")
    return _me(db, user)


@router.post("/sync")
def sync(user=Depends(get_current_user), db: Session = Depends(get_db)):
    """"I already paid": looks for an active subscription under the account's email."""
    try:
        custs = _stripe("GET", "/customers", params={"email": user.email, "limit": 10}).get("data", [])
        best = None
        for c in custs:
            for s in _stripe("GET", "/subscriptions", params={"customer": c["id"], "status": "all", "limit": 10}).get("data", []):
                if s.get("status") in ("active", "trialing", "past_due"):
                    best = s if not best or s.get("created", 0) > best.get("created", 0) else best
        if not best:
            _err(404, "no_subscription")
        _save_sub(db, user, best)
    except HTTPException:
        raise
    except Exception as e:
        print(f"[voice-model] sync failed: {e}")
        _err(502, "stripe_unavailable")
    return _me(db, user)


def _set_cancel(db, user, flag):
    row = db.query(VmSub).filter(VmSub.user_id == user.id).first()
    if not row or not row.sub_id or not _active(row):
        _err(404, "no_subscription")
    try:
        s = _stripe("POST", f"/subscriptions/{row.sub_id}", data={"cancel_at_period_end": "true" if flag else "false"})
        _save_sub(db, user, s)
    except Exception as e:
        print(f"[voice-model] cancel failed: {e}")
        _err(502, "stripe_unavailable")
    return _me(db, user)


@router.post("/cancel")
def cancel(user=Depends(get_current_user), db: Session = Depends(get_db)):
    """Ends the subscription at the end of the paid period (no new charge). Access stays until then."""
    return _set_cancel(db, user, True)


@router.post("/resume")
def resume(user=Depends(get_current_user), db: Session = Depends(get_db)):
    return _set_cancel(db, user, False)


# ═══════════════════════════════════════════ MEMBERS (paid, login) ═══════════════════════════════════════════
class GenIn(BaseModel):
    sentence: str
    context: Optional[str] = "auto"
    voice: Optional[str] = "auto"
    stream: Optional[bool] = False


@router.post("/generate")
def generate(b: GenIn, request: Request, user=Depends(get_current_user), db: Session = Depends(get_db)):
    text = _clean(b.sentence)
    ctx, vc = _opts(b.context, b.voice)
    row = _refresh(db, db.query(VmSub).filter(VmSub.user_id == user.id).first())
    if not _active(row):
        _err(402, "no_subscription")
    if not _rate_ok(f"user:{user.id}"):
        _err(429, "rate_limited")
    h = _hash(f"{text}|{ctx}|{vc}")          # a different context or voice is new audio, so it counts again
    today = _now().replace(hour=0, minute=0, second=0, microsecond=0)
    repeat = db.query(VmGen).filter(VmGen.kind == "member", VmGen.user_id == user.id, VmGen.text_hash == h, VmGen.created_at >= today).first()
    used = _used_today(db, user)
    if not repeat and used + len(text) > CONFIG["dailyChars"]:
        _err(403, "daily_limit")
    req = None
    try:
        if b.stream:
            req, audio, info = _plan_stream(text, ctx, vc, check=not repeat)
        else:
            audio, info = _produce(text, ctx, vc, check=not repeat)
    except HTTPException:
        raise
    except Exception as e:
        print(f"[voice-model] member failed: {e}")
        _err(502, "unavailable")
    counted = 0 if repeat else len(text)
    row = VmGen(kind="member", user_id=user.id, ip=_ip(request), text_hash=h, chars=len(text), counted_chars=counted, voice=info["voice"],
                model=info["model"], cached=info["cached"], credits=info["credits"], llm_tokens=info["tokens"], cost_usd=info["cost"])
    db.add(row)
    db.commit()
    _remember_voice(db, user, vc)
    extra = {"usedToday": used + counted, "dailyLimit": CONFIG["dailyChars"]}
    if req:
        return _stream_payload(req, row.id, info, **extra)
    return _payload(audio, info, **extra)


@router.get("/stream")
def stream(t: str = "", db: Session = Depends(get_db)):
    """The recording, sent to the browser while ElevenLabs is still generating it. The link is signed, short-lived and made by /free or /generate.
    The finished recording is cached on disk, so Replay and repeats cost nothing. If ElevenLabs refuses, the sentence is not counted."""
    t0 = time.time()
    req = _unsign(t)
    if not req:
        _err(403, "expired")
    shaped, vid, model, settings = req["text"], req["voice"], req["model"], req["settings"]
    path = _audio_path(shaped, vid, model, settings)
    heads = {"Cache-Control": "no-store", "X-Accel-Buffering": "no"}
    if os.path.exists(path):
        with open(path, "rb") as f:
            return Response(content=f.read(), media_type="audio/mpeg", headers=heads)
    key = os.getenv("ELEVENLABS_API_KEY")

    def refund():
        try:
            if req.get("g"):
                db.query(VmGen).filter(VmGen.id == req["g"]).delete()
                db.commit()
        except Exception:
            db.rollback()

    if not key:
        refund()
        _err(502, "unavailable")
    try:
        c = _client()
        r = c.send(c.build_request("POST", f"https://api.elevenlabs.io/v1/text-to-speech/{vid}/stream", params={"output_format": "mp3_44100_128"},
                                   headers={"xi-api-key": key, "Content-Type": "application/json", "Accept": "audio/mpeg"},
                                   json={"text": shaped, "model_id": model, "voice_settings": settings}), stream=True)
    except Exception as e:
        print(f"[voice-model] stream failed: {e}")
        refund()
        _err(502, "unavailable")
    if r.status_code >= 300:
        try:
            print(f"[voice-model] stream elevenlabs {r.status_code}: {r.read()[:300]!r}")
        finally:
            r.close()
        refund()
        _err(502, "unavailable")
    print(f"[voice-model] ElevenLabs stream: model={model} voice={vid} headers_after={round((time.time() - t0) * 1000)}ms text={json.dumps(shaped, ensure_ascii=False)}")

    def gen():
        buf, ok, first = bytearray(), False, True
        try:
            for chunk in r.iter_bytes():
                if first:
                    first = False
                    print(f"[voice-model] timing stream first_audio_chunk={round((time.time() - t0) * 1000)}ms")
                buf += chunk
                yield chunk
            ok = True
        finally:
            r.close()
            if ok and buf:
                try:
                    os.makedirs(CACHE_DIR, exist_ok=True)
                    with open(path + ".tmp", "wb") as f:
                        f.write(buf)
                    os.replace(path + ".tmp", path)
                except Exception as e:
                    print(f"[voice-model] cache write: {e}")
                print(f"[voice-model] timing stream complete={round((time.time() - t0) * 1000)}ms")

    return StreamingResponse(gen(), media_type="audio/mpeg", headers=heads)


# ═══════════════════════════════════════════ COST REPORT (you only) ═══════════════════════════════════════════
@router.get("/stats")
def stats(secret: str = "", days: int = 7, db: Session = Depends(get_db)):
    """Actual API cost per generation. Open  /voice-model/stats?secret=<CRON_SECRET>&days=7"""
    sec = os.getenv("CRON_SECRET")
    if not sec or secret != sec:
        _err(403, "forbidden")
    since = _now() - timedelta(days=max(1, min(days, 90)))
    out = {}
    for kind in ("free", "member"):
        rows = db.query(func.count(VmGen.id), func.coalesce(func.sum(VmGen.cost_usd), 0), func.coalesce(func.sum(VmGen.credits), 0),
                        func.coalesce(func.sum(VmGen.chars), 0)).filter(VmGen.kind == kind, VmGen.created_at >= since).first()
        n, cost, credits, chars = rows
        cached = db.query(func.count(VmGen.id)).filter(VmGen.kind == kind, VmGen.created_at >= since, VmGen.cached == True).scalar() or 0  # noqa: E712
        out[kind] = {"generations": n, "cachedGenerations": cached, "characters": int(chars), "elevenLabsCredits": float(credits),
                     "estimatedCostUsd": round(float(cost), 4), "avgCostPerGenerationUsd": round(float(cost) / n, 5) if n else 0}
    out["days"] = days
    out["note"] = "Cost uses credits reported by ElevenLabs x VM_USD_PER_CREDIT (+ small LLM estimate). Set VM_USD_PER_CREDIT to your plan's real price."
    return out


# ═══════════════════════════════════════════ LISTENING PAGES (you only) ═══════════════════════════════════════════
_PAGE_CSS = ("<style>body{font:16px system-ui;max-width:820px;margin:24px auto;padding:0 14px}.r{padding:12px 0;border-bottom:1px solid #ddd}audio{width:100%;margin-top:6px}"
             "code{display:block;background:#f4f4f4;padding:10px;border-radius:6px;white-space:pre-wrap;font-size:13px;margin:6px 0 14px}small{color:#555}</style>")


def _need_secret(secret):
    sec = os.getenv("CRON_SECRET")
    if not sec or secret != sec:
        _err(403, "forbidden")


def _player(audio):
    return f'<audio controls preload="none" src="data:audio/mpeg;base64,{base64.b64encode(audio).decode()}"></audio>'


def _speak(text, interp, voice_key=None, voice_id=None, model=None):
    """Generates one performance and times it. Returns (audio, ms, shaped, settings, voice_id)."""
    model = model or _model()
    shaped, settings = _shape(text, interp, model)
    vid = voice_id or _voice_id(voice_key or interp["voice"])
    t0 = time.time()
    audio, cached, _cr = _tts(shaped, vid, model, settings)
    return audio, round((time.time() - t0) * 1000), cached, shaped, settings, vid


@router.get("/samples", response_class=HTMLResponse)
def samples(secret: str = "", text: str = "I was hoping to see you again tonight.", ctx: str = "romantic", ids: str = ""):
    """/voice-model/samples?secret=<CRON_SECRET>&ctx=romantic&text=...   The same sentence and the same delivery plan in every approved voice,
    the alternative premium candidates, and any extra ElevenLabs voice ids you pass as &ids=ID1,ID2 (copy ids from the Voice Library)."""
    _need_secret(secret)
    text = " ".join(text.split())[:CONFIG["maxChars"]] or "I was hoping to see you again tonight."
    ctx = ctx if ctx in CONTEXTS else "auto"
    interp, _ = _interpret(text, ctx, "auto")
    items = [(f'{v["name"]} · approved set' + ("" if k in _approved() else " (not in voice_approved.json)"), v["gender"], v["desc"], k, _voice_id(k)) for k, v in VOICES.items()]
    items += [(f'{v["name"]} · candidate', v["gender"], v["desc"], k, v["id"]) for k, v in CANDIDATES.items()]
    items += [(f"extra voice {x.strip()}", "?", "voice id you supplied", "", x.strip()) for x in ids.split(",") if x.strip()]

    def one(it):
        name, gender, desc, key, vid = it
        try:
            audio, ms, cached, shaped, settings, _v = _speak(text, interp, voice_id=vid)
            return f'<div class="r"><b>{_html.escape(name)}</b> <small>({gender}) {_html.escape(desc)} · {vid} · {ms} ms{" (cached)" if cached else ""}</small><br>{_player(audio)}</div>'
        except Exception as e:
            return f'<div class="r"><b>{_html.escape(name)}</b> <small>{vid}</small><br><em>failed: {_html.escape(str(e)[:160])}</em></div>'

    with ThreadPoolExecutor(max_workers=5) as ex:
        rows = list(ex.map(one, items))
    shaped, settings = _shape(text, interp, _model())
    plan = {k: interp.get(k) for k in ("context", "intention", "emotion", "tempo", "intensity", "pitch_variation", "stress", "pauses", "ending", "performance")}
    return HTMLResponse(f"""<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">{_PAGE_CSS}
<h2>Voice comparison</h2><p><b>{_html.escape(text)}</b><br><small>model: {_html.escape(_model())}</small></p>
<code>text sent: {_html.escape(shaped)}\nsettings: {_html.escape(json.dumps(settings))}\nplan: {_html.escape(json.dumps(plan, ensure_ascii=False))}</code>{''.join(rows)}""")


@router.get("/benchmarks", response_class=HTMLResponse)
def benchmarks(secret: str = "", voice: str = "both", models: str = "", ctxvoice: str = ""):
    """/voice-model/benchmarks?secret=<CRON_SECRET>   (both female and male; add &voice=male or &voice=female for one)
    The two reference sentences, on the standard model AND on eleven_v3 (or &models=a,b), with the plan, the exact text and settings sent to
    ElevenLabs, the time each stage took, and the audio. Use it to compare the models and to send samples."""
    _need_secret(secret)
    vcs = [voice] if voice in ("female", "male") else ["female", "male"]
    mlist = [m.strip() for m in (models or "eleven_multilingual_v2,eleven_v3").split(",") if m.strip()]
    blocks = []
    for b, vc in [(b, v) for v in vcs for b in BENCHMARKS]:
        t0 = time.time()
        interp, tokens = _interpret(b["text"], b["context"], vc)
        a_ms = round((time.time() - t0) * 1000)
        plan = {k: interp.get(k) for k in ("context", "intention", "emotion", "voice", "tempo", "intensity", "pitch_variation", "stress", "pauses", "ending", "performance")}
        blocks.append(f'<h2>{_html.escape(CONTEXTS[b["context"]]["label"])} · {vc} voice</h2><p><b>{_html.escape(b["text"])}</b><br><small>reference: {_html.escape(b["reference"])} · {_html.escape(b["brief"])}</small></p>'
                      f'<code>analysis: {a_ms} ms{" (cached)" if not tokens else f", {tokens} tokens"}\nplan: {_html.escape(json.dumps(plan, ensure_ascii=False))}</code>')
        for m in mlist:
            try:
                audio, ms, cached, shaped, settings, vid = _speak(b["text"], interp, model=m)
                req = {"voice_id": vid, "model_id": m, "text": shaped, "voice_settings": settings}
                blocks.append(f'<div class="r"><b>{_html.escape(m)}</b> · {_html.escape(VOICES[interp["voice"]]["name"])} · speech generation {ms} ms{" (cached)" if cached else ""}<br>{_player(audio)}<code>{_html.escape(json.dumps(req, indent=1, ensure_ascii=False))}</code></div>')
            except Exception as e:
                blocks.append(f'<div class="r"><b>{_html.escape(m)}</b> <em>failed: {_html.escape(str(e)[:200])}</em></div>')
    return HTMLResponse(f'<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">{_PAGE_CSS}<h1>Benchmark performances</h1>{"".join(blocks)}')


@router.get("/compare", response_class=HTMLResponse)
def compare(secret: str = "", text: str = "I was hoping to see you again tonight.", ctx: str = "auto", voice: str = "auto"):
    """/voice-model/compare?secret=<CRON_SECRET>&text=...&ctx=romantic&voice=female
    Sample A = the original sentence straight to ElevenLabs. Sample B = after Voice Control AI. Same voice, model and settings; exact requests shown."""
    _need_secret(secret)
    text = " ".join(text.split())[:CONFIG["maxChars"]] or "I was hoping to see you again tonight."
    c, v = _opts(ctx, voice)
    interp, _ = _interpret(text, c, v)
    model = _model()
    vid = _voice_id(interp["voice"])
    shaped, settings = _shape(text, interp, model)
    boxes = []
    for label, body in (("Sample A: original sentence directly through ElevenLabs", text), ("Sample B: processed by Voice Control AI", shaped)):
        req = {"voice_id": vid, "model_id": model, "text": body, "voice_settings": settings}
        try:
            t0 = time.time()
            audio, _c2, _cr = _tts(body, vid, model, settings)
            player = f'{_player(audio)}<small>{round((time.time() - t0) * 1000)} ms</small>'
        except Exception as e:
            player = f"<em>failed: {_html.escape(str(e)[:200])}</em>"
        boxes.append(f"<h3>{_html.escape(label)}</h3>{player}<code>{_html.escape(json.dumps(req, indent=1, ensure_ascii=False))}</code>")
    plan = {k: interp.get(k) for k in ("context", "intention", "emotion", "voice", "tempo", "intensity", "pitch_variation", "stress", "pauses", "ending", "performance")}
    same = "<p><b>The intelligence decided no change to the text was needed, so A and B are the same request.</b></p>" if shaped == text else ""
    return HTMLResponse(f"""<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">{_PAGE_CSS}
<h2>Sample A and Sample B</h2><p>Voice: <b>{_html.escape(VOICES[interp['voice']]['name'])}</b> ({_html.escape(vid)}) · model: <b>{_html.escape(model)}</b></p>{same}{''.join(boxes)}
<h3>Delivery plan from the intelligence</h3><code>{_html.escape(json.dumps(plan, indent=1, ensure_ascii=False))}</code>""")
