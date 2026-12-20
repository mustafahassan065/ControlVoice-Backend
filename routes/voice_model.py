"""
Voice Control AI: "How should I say this?"  (audio-only speech modelling)         routes/voice_model.py   router prefix: /voice-model

main.py:   from routes import voice_model      app.include_router(voice_model.router)
env:       ELEVENLABS_API_KEY   (text-to-speech)
           OPENAI_API_KEY       (already exists; used for the small sentence-interpretation model + free moderation)
           STRIPE_SECRET_KEY    (restricted key: Checkout Sessions = read, Subscriptions = write, Customers = read)
knowledge:  voice_playbook.md + voice_examples.json  (same folder as this file; the Voice Control book's methodology. Edit them, no code change needed)
elevenlabs key permissions: Text to Speech (required) + Voices: read (optional; lets the code replace a missing voice automatically)
optional:  ELEVENLABS_MODEL (default eleven_multilingual_v2), VM_USD_PER_CREDIT (default 0.0003 = $0.30 per 1,000 credits, only for the cost log),
           VM_FREE_DAILY_GENS (default 400, max free demos per day for the whole site), VM_CACHE_DIR (default ./vm_cache),
           CRON_SECRET (protects /voice-model/stats)

No Tavus, no avatar, no video, no microphone, no speech recognition. Free: 2 sentences per LOGGED-IN user (counted per account, not per browser or IP).
Paid (weekly $4.99 / monthly $9.99 via Stripe Payment Links): 1,000 characters per day, unlimited replays (replays never reach the server).
"""
import base64
import hashlib
import html as _html
import json
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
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

# Curated voices (ElevenLabs premade voices: warm, rounded, natural). The code checks they exist in your account and, if one is
# missing, swaps in another voice of the same gender automatically. Listen with /voice-model/samples and replace any id you dislike.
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

# Communication contexts (client table). f / m = voice used when the user asks for a female / male voice.
# intensity / pitch (pitch variation) / tempo are the BASE delivery; the AI adjusts them for the exact sentence.
def _c(label, delivery, intensity, tempo, pitch, tag, f, m, public=True):
    return {"label": label, "delivery": delivery, "intensity": intensity, "tempo": tempo, "pitch": pitch, "tag": tag, "f": f, "m": m, "public": public}


CONTEXTS = {
    "business":     _c("Business meeting",      "Calm, confident, intelligent",       0.45, "medium", 0.30, "[calmly]",      "matilda_f", "brian_m"),
    "presentation": _c("Executive presentation", "Authoritative, charismatic, engaging", 0.60, "medium", 0.55, "[confidently]", "alice_f",   "daniel_m"),
    "interview":    _c("Job interview",         "Competent, approachable, assured",   0.50, "medium", 0.45, "[warmly]",      "matilda_f", "eric_m"),
    "romantic":     _c("Romantic date",         "Warm, intimate, attractive, relaxed", 0.30, "slow",   0.40, "[softly]",      "lily_f",    "george_m"),
    "negotiation":  _c("Negotiation",           "Composed, persuasive, controlled",   0.30, "slow",   0.25, "[calmly]",      "matilda_f", "brian_m"),
    "friendly":     _c("Friendly conversation", "Natural, spontaneous, expressive",   0.60, "medium", 0.65, "[warmly]",      "jessica_f", "george_m"),
    "ielts":        _c("IELTS speaking",        "Fluent, articulate, conversational", 0.50, "medium", 0.50, "[calmly]",      "alice_f",   "daniel_m"),
    "public":       _c("Public speaking",       "Inspiring, dynamic, compelling",     0.70, "medium", 0.70, "[confidently]", "alice_f",   "daniel_m"),
    "general":      _c("Natural conversation",  "Natural, confident, conversational", 0.45, "medium", 0.40, "[calmly]",      "matilda_f", "eric_m", public=False),
}

# Voice Control book knowledge base (playbook + annotated examples), loaded from files next to this module.
PLAYBOOK_PATH = os.getenv("VM_PLAYBOOK", str(Path(__file__).resolve().parent / "voice_playbook.md"))
EXAMPLES_PATH = os.getenv("VM_EXAMPLES", str(Path(__file__).resolve().parent / "voice_examples.json"))

CACHE_DIR = os.getenv("VM_CACHE_DIR", "vm_cache")
PAUSE_MIN_WORDS = 14          # shorter sentences never get an extra pause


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


def _moderated_ok(text):
    """OpenAI moderation is free. Fails open so a network error never blocks a real user."""
    k = os.getenv("OPENAI_API_KEY")
    if not k:
        return True
    try:
        with httpx.Client(timeout=8) as c:
            r = c.post("https://api.openai.com/v1/moderations", headers={"Authorization": f"Bearer {k}"},
                       json={"model": "omni-moderation-latest", "input": text})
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
    """Retrieval: most relevant annotated examples. Forced context -> 6 from it. Auto -> the best match from every context."""
    ex = _knowledge()["examples"]
    tw = _wordset(text)

    def score(e):
        return len(tw & _wordset(e.get("sentence", "")))

    if ctx in CONTEXTS:
        pool = sorted((e for e in ex if e.get("context") == ctx), key=lambda e: -score(e))
        return pool[:6]
    out = []
    for c in CONTEXTS:
        pool = sorted((e for e in ex if e.get("context") == c), key=lambda e: -score(e))
        out += pool[:1]
    return out


def _fmt_example(e):
    j = lambda v: ", ".join(v) if isinstance(v, list) and v else "none"
    return (f'- "{e.get("sentence")}" -> context: {e.get("context")}; intention: {e.get("intention")}; tone: {e.get("tone")}; tempo: {e.get("tempo")}; '
            f'stress: {j(e.get("stress"))}; pause after: {j(e.get("pauses"))}; ending: {e.get("ending")}; performance: {e.get("performance")}')


# ═════════════════════════════════════ INTERPRETATION LAYER (small model + book knowledge) ═════════════════════════════════════
def _build_prompt(text, ctx, vc):
    kb = _knowledge()
    ctxlist = "\n".join(f'- "{k}" ({v["label"]}): desired vocal impression = {v["delivery"]}' for k, v in CONTEXTS.items() if v["public"])
    voices = "\n".join(f'- {k}: {v["desc"]}' for k, v in VOICES.items())
    ctxrule = f'The context is FIXED by the user: "{ctx}". Use it.' if ctx in CONTEXTS else 'If the context is unclear, use "general" (natural, confident, conversational).'
    voicerule = {"female": "The user wants a FEMALE voice: choose only a female voice.",
                 "male": "The user wants a MALE voice: choose only a male voice."}.get(vc, "Choose the voice that best fits the context and emotion.")
    examples = "\n".join(_fmt_example(e) for e in _pick_examples(text, ctx))
    return f"""You are the speech-modelling intelligence of Voice Control AI. You apply the Voice Control Method of Sevil Velsha
(her book "Voice Control") to decide HOW a sentence should be delivered. You do not just read words: you direct a performance.

KNOWLEDGE BASE (apply these principles):
{kb["playbook"]}

ANNOTATED EXAMPLES (study how the method is applied; ↓ falling ending, ↑ rising ending, CAPITALS = logical stress, … = pause):
{examples}

TASK. A user typed ONE English sentence. Never change, add or remove any word.
1. Analyse the vocabulary, meaning, emotional intention and likely situation.
2. Choose the communication context from this list and follow its desired vocal impression:
{ctxlist}
{ctxrule}
3. Design the delivery with the method: emotional tone, logical stress, pitch movement and range, tempo, energy and the ending intonation.
MINIMAL INTERVENTION (very important): analyse every sentence, but intervene only when linguistically justified. Natural connected speech comes first; the speech model already produces natural rhythm and fluency.
- Short conversational sentences (under 14 words): "pauses" must be [] and "stress" at most 1 word. Never split a sentence into fragments.
- Longer sentences: at most ONE pause, and only after a word that already ends with a comma, semicolon or colon.
- Never add commas, ellipses, dashes or pause marks. The sentence is spoken as one continuous utterance.
- Put your effort into choosing the right voice, emotional tone, tempo and energy, and into understanding the thought groups and the communicative intention.
The annotated examples below show the method's notation; in the real audio their pauses and stress marks are applied only under the rules above.
4. Choose the voice. {voicerule}
{voices}

Return ONLY valid JSON:
{{
 "context": one of {json.dumps([k for k, v in CONTEXTS.items() if v["public"]] + ["general"])},
 "intention": "what the speaker wants to achieve (3-6 words)",
 "emotion": "one or two words",
 "voice": one of {json.dumps(list(VOICES))},
 "intensity": number 0.0-1.0 (vocal energy: 0 = very calm, 1 = very expressive),
 "tempo": "slow" | "medium" | "fast",
 "pitch_variation": number 0.0-1.0 (0 = flat and controlled, 1 = very melodic),
 "stress": [ the exact words (as typed) that carry the logical stress, at most 1 for short sentences and at most 3 for long ones ],
 "pauses": [ {{"after_word": the exact word (as typed) after which to pause, "length": "short" | "medium" | "long"}} ]   (usually empty []),
 "ending": "falling" | "rising" | "level",
 "tag": a 1-3 word delivery tag in square brackets for an expressive model, e.g. "[softly]" "[warmly]" "[calmly]" "[confidently]" "[firmly]",
 "performance": the sentence written with CAPITALS for stress, … for pauses and ↓ or ↑ at the end
}}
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


def _finish(d, ctx, vc, text=""):
    """Validates the model's answer and blends it with the chosen context profile (the profile sets the base delivery)."""
    key = ctx if ctx in CONTEXTS else (d.get("context") if d.get("context") in CONTEXTS else "general")
    p = CONTEXTS[key]
    d["context"] = key
    voice = d.get("voice") if d.get("voice") in VOICES else p["f"]
    if vc in ("female", "male") and VOICES[voice]["gender"] != vc:
        voice = p["f"] if vc == "female" else p["m"]
    d["voice"] = voice
    d["intensity"] = round(0.5 * p["intensity"] + 0.5 * _num(d, "intensity", p["intensity"]), 2)
    d["pitch_variation"] = round(0.5 * p["pitch"] + 0.5 * _num(d, "pitch_variation", p["pitch"]), 2)
    if d.get("tempo") not in ("slow", "medium", "fast"):
        d["tempo"] = p["tempo"]
    tag = str(d.get("tag") or p["tag"])
    d["tag"] = tag if tag.startswith("[") and tag.endswith("]") and len(tag) <= 24 else p["tag"]
    words = text.split(" ") if text else []
    st = []
    for x in (d.get("stress") or [])[:4]:
        for tok in ([x] if isinstance(x, int) else str(x).split()):      # a phrase stresses each of its words
            try:
                i = _find_word(words, tok)
            except Exception:
                i = None
            if i is not None and i not in st:
                st.append(i)
    d["stress"] = st[:3]
    ps = []
    for q in (d.get("pauses") or [])[:3]:
        try:
            i = _find_word(words, q.get("after_word"))
        except Exception:
            i = None
        if i is not None:
            ps.append({"after_word": i, "length": q.get("length") if q.get("length") in ("short", "medium", "long") else "medium"})
    # server-side guarantee: no extra pauses in short sentences; at most one, only at punctuation the sentence already has
    keep = []
    if len(words) >= PAUSE_MIN_WORDS:
        for q in ps:
            if words[q["after_word"]].rstrip()[-1:] in ",;:":
                keep = [q]
                break
    d["pauses"] = keep
    if len(words) < PAUSE_MIN_WORDS:
        d["stress"] = d["stress"][:1]
    if d.get("ending") not in ("falling", "rising", "level"):
        d["ending"] = "falling"
    d["performance"] = str(d.get("performance") or "")[:300]
    return d


def _interpret(text, ctx="auto", vc="auto"):
    """Returns (interpretation dict, tokens used). Interpretations are cached on disk by sentence + context + voice + knowledge-base version."""
    kb = _knowledge()
    path = os.path.join(CACHE_DIR, "i3_" + _hash(f"{kb['ver']}|{text}|{ctx}|{vc}") + ".json")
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
        body = {"model": CONFIG["interpreter"], "temperature": 0.3, "max_tokens": 500, "response_format": {"type": "json_object"},
                "messages": [{"role": "user", "content": _build_prompt(text, ctx, vc)}]}
        with httpx.Client(timeout=25) as c:
            r = c.post("https://api.openai.com/v1/chat/completions", headers={"Authorization": f"Bearer {key}"}, json=body)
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


def _shape(text, interp, model):
    """Turns the interpretation into (text for ElevenLabs, voice_settings). The sentence is sent as ONE continuous utterance and the
    WORDS are never changed. By default nothing is inserted: no commas, ellipses, dashes or capitals. Only (a) one short <break> in a LONG
    sentence on the standard model, at a punctuation mark that is already there, and (b) for eleven_v3 one emotional delivery tag
    (turn off with VM_TAGS=0). Capitals for stress are off unless VM_STRESS_CAPS=1 (eleven_v3 only)."""
    words = text.split(" ")
    v3 = model.startswith("eleven_v3")
    out = []
    pause = {}
    if not v3:
        for p in (interp.get("pauses") or [])[:1]:
            try:
                i = int(p.get("after_word"))
            except Exception:
                continue
            if len(words) >= PAUSE_MIN_WORDS and 0 <= i < len(words) - 1 and words[i].rstrip()[-1:] in ",;:":
                pause[i] = {"short": 0.2, "medium": 0.3, "long": 0.4}.get(p.get("length"), 0.3)
    caps = v3 and os.getenv("VM_STRESS_CAPS") == "1"
    stress = {i for i in (interp.get("stress") or []) if isinstance(i, int) and 0 <= i < len(words)}
    for i, w in enumerate(words):
        out.append(w.upper() if (caps and i in stress and len(w.strip(".,!?;:'\"")) > 1) else w)
        if i in pause:
            out.append(f'<break time="{pause[i]:.1f}s" />')
    shaped = " ".join(out)
    if v3 and os.getenv("VM_TAGS", "1") != "0":
        shaped = f"{interp.get('tag', '[calmly]')} {shaped}"
    inten = float(interp.get("intensity", 0.45))
    pitch = float(interp.get("pitch_variation", 0.45))
    stability = round(max(0.3, min(0.85, 0.80 - 0.45 * inten - 0.2 * (pitch - 0.5))), 2)
    if v3:
        mix = (inten + pitch) / 2
        stability = 0.0 if mix > 0.66 else 0.5 if mix > 0.2 else 1.0     # v3 accepts 0.0 (creative) / 0.5 (natural) / 1.0 (robust)
    settings = {"stability": stability, "similarity_boost": 0.8, "style": round(0.10 + 0.45 * inten, 2), "use_speaker_boost": True}
    speed = {"slow": 0.92, "medium": 1.0, "fast": 1.06}.get(interp.get("tempo"), 1.0)
    if not v3 and speed != 1.0:
        settings["speed"] = speed
    return shaped, settings


# ═════════════════════════════════════ ELEVENLABS ═════════════════════════════════════
_vr = {"t": 0.0, "map": {}}
_vr_lock = threading.Lock()


def _voice_ids():
    """VOICES key -> ElevenLabs voice id. Checks (every 6 h) that each id exists in the account; a missing one is replaced by
    another voice of the same gender. Needs the key's 'Voices: read' permission; without it the configured ids are used as they are."""
    now = time.time()
    if _vr["map"] and now - _vr["t"] < 6 * 3600:
        return _vr["map"]
    with _vr_lock:
        if _vr["map"] and now - _vr["t"] < 6 * 3600:
            return _vr["map"]
        base = {k: v["id"] for k, v in VOICES.items()}
        key = os.getenv("ELEVENLABS_API_KEY")
        try:
            with httpx.Client(timeout=15) as c:
                r = c.get("https://api.elevenlabs.io/v1/voices", headers={"xi-api-key": key})
            if r.status_code >= 300:
                raise RuntimeError(f"http {r.status_code}")
            avail = {v["voice_id"]: v for v in (r.json().get("voices") or [])}
            out = dict(base)
            used = {vid for vid in base.values() if vid in avail}
            for k, v in VOICES.items():
                if v["id"] in avail:
                    continue
                cands = [(0 if (vv.get("category") == "premade") else 1, vid) for vid, vv in avail.items()
                         if (vv.get("labels") or {}).get("gender") == v["gender"] and vid not in used]
                if cands:
                    out[k] = sorted(cands)[0][1]
                    used.add(out[k])
                    print(f"[voice-model] voice {k} not in this account, using {out[k]} instead")
            _vr.update(t=now, map=out)
        except Exception as e:
            print(f"[voice-model] voices list unavailable ({e}); using configured ids")
            _vr.update(t=now - 6 * 3600 + 600, map=base)      # try again in 10 minutes
        return _vr["map"]


class _VoiceMissing(RuntimeError):
    pass


def _tts(shaped, voice, model, settings):
    """One ElevenLabs request for the whole utterance (cached on disk). Returns (mp3, cached, credits)."""
    key = os.getenv("ELEVENLABS_API_KEY")
    if not key:
        raise RuntimeError("ELEVENLABS_API_KEY missing")
    path = os.path.join(CACHE_DIR, "a_" + _hash(json.dumps([shaped, voice, model, settings], sort_keys=True)) + ".mp3")
    if os.path.exists(path):
        with open(path, "rb") as f:
            return f.read(), True, 0.0
    print(f"[voice-model] ElevenLabs request: model={model} voice={voice} settings={json.dumps(settings)} text={json.dumps(shaped, ensure_ascii=False)}")
    with httpx.Client(timeout=45) as c:
        r = c.post(f"https://api.elevenlabs.io/v1/text-to-speech/{voice}", params={"output_format": "mp3_44100_128"},
                   headers={"xi-api-key": key, "Content-Type": "application/json", "Accept": "audio/mpeg"},
                   json={"text": shaped, "model_id": model, "voice_settings": settings})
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


def _synthesize(text, interp):
    model = _model()
    ids = _voice_ids()
    gender = VOICES[interp["voice"]]["gender"]
    order = [interp["voice"]] + [k for k, v in VOICES.items() if v["gender"] == gender and k != interp["voice"]][:2]
    shaped, settings = _shape(text, interp, model)
    last = ""
    for vk in order:
        try:
            audio, cached, credits = _tts(shaped, ids.get(vk) or VOICES[vk]["id"], model, settings)
            return audio, cached, credits, model
        except _VoiceMissing as e:
            last = f"voice {vk}: {e}"
            print(f"[voice-model] {last}; trying another {gender} voice")
    raise RuntimeError(last or "no voice available")


def _produce(text, ctx="auto", vc="auto"):
    """interpret + synthesize. Returns (mp3, info) where info has the cost fields for the log."""
    interp, tokens = _interpret(text, ctx, vc)
    audio, cached, credits, model = _synthesize(text, interp)
    cost = credits * CONFIG["usdPerCredit"] + tokens * 0.0000004   # gpt-4o-mini ≈ $0.15/M in, $0.60/M out
    return audio, {"voice": interp["voice"], "model": model, "cached": cached, "credits": credits, "tokens": tokens,
                   "cost": round(cost, 6), "emotion": interp.get("emotion"), "intention": interp.get("intention"),
                   "context": CONTEXTS[interp["context"]]["label"], "plan": interp}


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
    return dict({"audio": base64.b64encode(audio).decode(), "mime": "audio/mpeg", "emotion": info.get("emotion"), "context": info.get("context")}, **extra)


# ═══════════════════════════════════════ FREE (2 sentences per logged-in account) ═══════════════════════════════════════
class FreeIn(BaseModel):
    sentence: str
    context: Optional[str] = "auto"
    voice: Optional[str] = "auto"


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
    if h not in used and not _moderated_ok(text):
        _err(400, "not_allowed")
    try:
        audio, info = _produce(text, ctx, vc)
    except Exception as e:
        print(f"[voice-model] free failed: {e}")
        _err(502, "unavailable")            # nothing is counted when generation fails
    db.add(VmGen(kind="free", user_id=user.id, ip=ip, text_hash=h, chars=len(text), counted_chars=0, voice=info["voice"], model=info["model"],
                 cached=info["cached"], credits=info["credits"], llm_tokens=info["tokens"], cost_usd=info["cost"]))
    db.commit()
    _remember_voice(db, user, vc)
    left = max(0, CONFIG["freeSentences"] - len(used | {h}))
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
    if not repeat and not _moderated_ok(text):
        _err(400, "not_allowed")
    try:
        audio, info = _produce(text, ctx, vc)
    except Exception as e:
        print(f"[voice-model] member failed: {e}")
        _err(502, "unavailable")
    counted = 0 if repeat else len(text)
    db.add(VmGen(kind="member", user_id=user.id, ip=_ip(request), text_hash=h, chars=len(text), counted_chars=counted, voice=info["voice"],
                 model=info["model"], cached=info["cached"], credits=info["credits"], llm_tokens=info["tokens"], cost_usd=info["cost"]))
    db.commit()
    _remember_voice(db, user, vc)
    return _payload(audio, info, usedToday=used + counted, dailyLimit=CONFIG["dailyChars"])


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


# ═══════════════════════════════════════════ VOICE COMPARISON (you only) ═══════════════════════════════════════════
@router.get("/samples", response_class=HTMLResponse)
def samples(secret: str = "", text: str = "I have a plan to save this project.", ctx: str = "business"):
    """Open /voice-model/samples?secret=<CRON_SECRET>&ctx=romantic&text=I%20hope%20to%20see%20you%20again%20tonight.
    The same sentence and the same delivery plan in every curated voice, so you can listen and compare in one page."""
    sec = os.getenv("CRON_SECRET")
    if not sec or secret != sec:
        _err(403, "forbidden")
    text = " ".join(text.split())[:CONFIG["maxChars"]] or "I have a plan to save this project."
    ctx = ctx if ctx in CONTEXTS else "auto"
    interp, _ = _interpret(text, ctx, "auto")
    rows = []
    for k, v in VOICES.items():
        try:
            audio, _c2, credits, model = _synthesize(text, dict(interp, voice=k))
            src = "data:audio/mpeg;base64," + base64.b64encode(audio).decode()
            body = f'<audio controls preload="none" src="{src}"></audio>'
        except Exception as e:
            body = f"<em>failed: {_html.escape(str(e)[:160])}</em>"
        rows.append(f'<div class="r"><b>{_html.escape(v["name"])}</b> <small>({v["gender"]}) {_html.escape(v["desc"])}</small><br>{body}</div>')
    plan = _html.escape(json.dumps({k: interp.get(k) for k in ("context", "intention", "emotion", "tempo", "intensity", "pitch_variation", "ending", "performance")}, ensure_ascii=False))
    return HTMLResponse(f"""<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<style>body{{font:16px system-ui;max-width:760px;margin:24px auto;padding:0 14px}}.r{{padding:12px 0;border-bottom:1px solid #ddd}}audio{{width:100%;margin-top:6px}}code{{display:block;background:#f4f4f4;padding:8px;border-radius:6px;white-space:pre-wrap}}</style>
<h2>Voice comparison</h2><p><b>{_html.escape(text)}</b></p><code>{plan}</code>{''.join(rows)}""")


# ═══════════════════════════════ SAMPLE A vs SAMPLE B (you only) ═══════════════════════════════
@router.get("/compare", response_class=HTMLResponse)
def compare(secret: str = "", text: str = "I was hoping to see you again tonight.", ctx: str = "auto", voice: str = "auto"):
    """Open /voice-model/compare?secret=<CRON_SECRET>&text=...&ctx=romantic&voice=female
    Sample A = the original sentence straight to ElevenLabs. Sample B = the same sentence after Voice Control AI.
    Same voice, same model, same settings. The exact request sent for each is shown under its player."""
    sec = os.getenv("CRON_SECRET")
    if not sec or secret != sec:
        _err(403, "forbidden")
    text = " ".join(text.split())[:CONFIG["maxChars"]] or "I was hoping to see you again tonight."
    c, v = _opts(ctx, voice)
    interp, _ = _interpret(text, c, v)
    model = _model()
    vid = _voice_ids().get(interp["voice"]) or VOICES[interp["voice"]]["id"]
    shaped, settings = _shape(text, interp, model)
    boxes = []
    for label, body in (("Sample A: original sentence directly through ElevenLabs", text), ("Sample B: processed by Voice Control AI", shaped)):
        req = {"voice_id": vid, "model_id": model, "text": body, "voice_settings": settings}
        try:
            audio, _c2, _cr = _tts(body, vid, model, settings)
            player = f'<audio controls src="data:audio/mpeg;base64,{base64.b64encode(audio).decode()}"></audio>'
        except Exception as e:
            player = f"<em>failed: {_html.escape(str(e)[:200])}</em>"
        boxes.append(f"<h3>{_html.escape(label)}</h3>{player}<code>{_html.escape(json.dumps(req, indent=1, ensure_ascii=False))}</code>")
    plan = {k: interp.get(k) for k in ("context", "intention", "emotion", "voice", "tempo", "intensity", "pitch_variation", "stress", "pauses", "ending", "performance")}
    same = "<p><b>The intelligence decided no change to the text was needed, so A and B are the same request.</b> The difference then comes from voice choice and settings.</p>" if shaped == text else ""
    return HTMLResponse(f"""<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<style>body{{font:16px system-ui;max-width:780px;margin:24px auto;padding:0 14px}}audio{{width:100%}}code{{display:block;background:#f4f4f4;padding:10px;border-radius:6px;white-space:pre-wrap;font-size:13px;margin:6px 0 18px}}</style>
<h2>Sample A and Sample B</h2><p>Voice: <b>{_html.escape(VOICES[interp['voice']]['name'])}</b> ({_html.escape(vid)}) · model: <b>{_html.escape(model)}</b></p>{same}{''.join(boxes)}
<h3>Delivery plan from the intelligence</h3><code>{_html.escape(json.dumps(plan, indent=1, ensure_ascii=False))}</code>""")
