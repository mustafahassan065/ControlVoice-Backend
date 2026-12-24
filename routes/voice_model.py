"""
Voice Control AI: "How should I say this?"  (audio-only speech modelling)         routes/voice_model.py   router prefix: /voice-model

main.py:   from routes import voice_model      app.include_router(voice_model.router)
env:       ELEVENLABS_API_KEY   (text-to-speech)
           OPENAI_API_KEY       (already exists; used for the small sentence-interpretation model + free moderation)
           STRIPE_SECRET_KEY    (restricted key: Checkout Sessions = read, Subscriptions = write, Customers = read)
knowledge:  voice_playbook.md + voice_examples.json  (same folder as this file; the Voice Control book's methodology. Edit them, no code change needed)
elevenlabs key permissions: Text to Speech (required) + Voices: read (optional; lets the code replace a missing voice automatically)
voices:     voice_approved.json (optional) = {"approved": ["heather_f", "george_m", ...]}  only these voices are ever used; nothing falls back to an unapproved voice
tuning:    VM_SPEED_SCALE (multiplier on every speaking speed, default 1.0), VM_STRESS_CAPS=0 (no capitals for stress on v3), VM_TAGS=0 (no v3 emotion tag),
           VM_END_PUNCT=0 (never add a final full stop), VM_VOICE_<KEY>=<voice id> (swap one voice id without editing code, e.g. VM_VOICE_LILY_F)
guests:     /voice-model/demo = the first free sentence without any account (1 per browser, anonymous id + IP limits); the second free sentence needs the normal site sign-up (/free).
top-ups:    VM_TOPUP_LINK (Stripe Payment Link for the extra-characters pack), VM_TOPUP_CHARS (characters per pack, default 500), VM_TOPUP_PRICE (label shown, default $2.99), VM_TOPUP_PRICE_ID (optional Stripe price id to verify)
            the Payment Link must redirect to  https://voicecontrol.tech/how-to-say-it?topup=1&session_id={CHECKOUT_SESSION_ID}
streaming:  the page asks for stream=true: the server analyses the sentence, then the browser plays the recording while ElevenLabs is still generating it.
           If you use nginx add  proxy_buffering off;  for /voice-model/stream (the code also sends X-Accel-Buffering: no). VM_STREAM_SECRET (optional, signs the short-lived stream links; default CRON_SECRET)
optional:  ELEVENLABS_MODEL (default eleven_v4; also eleven_v4_turbo, eleven_v3, eleven_multilingual_v2), VM_USD_PER_CREDIT (default 0.0003 = $0.30 per 1,000 credits, only for the cost log),
           VM_FREE_DAILY_GENS (default 400, max free demos per day for the whole site), VM_CACHE_DIR (default ./vm_cache),
           CRON_SECRET (protects /voice-model/stats)

emails:     email_service.py (Resend, same sender as the rest of the site) sends, once per event and in the background: welcome (first recording), subscription thank-you + payment summary + access link,
            top-up confirmation, and the "free sentences used" plans email. VM_EMAILS=0 switches them off; VM_PRICE_WEEKLY / VM_PRICE_MONTHLY change the price text in the emails ($4.99 / $9.99).
            Put email_service.py where the other modules import it from (the code tries email_service, services.email_service, routes.email_service).
voices:     calibration per voice with VM_CAL_<VOICEKEY>_STABILITY / _STABILITY_MAX / _FALL_TAG / _NO_FINAL_CAPS (e.g. VM_CAL_HEATHER_F_STABILITY=0.5); test with /voice-model/lab?secret=..&voice=both&matrix=1
verifying:  pitch_check.py (needs numpy + ffmpeg) measures the final tone, pauses and rate of a recording. The test bench shows its verdict next to every audio.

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
    "freeSentences": 2,                      # in total: 1 anonymous demo + 1 after sign-up (the demo counts)
    "demoSentences": 1,                      # without any account
    "demoPerIpDay": int(os.getenv("VM_DEMO_PER_IP_DAY", "12")),   # anonymous demos allowed per IP per day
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
    "heather_f": {"gender": "female", "name": "Heather", "id": "plP9aw1rizYgjFfuvLQ7", "desc": "Heather: warm, raspy American female voice (the SAIT female voice)"},
    "glen_m":    {"gender": "male",   "name": "Glen",    "id": "EWx0RRDmpbbmVRmQfzC0", "desc": "Glen: deep, warm, intimate male voice (the SAIT romantic male voice; professional voice clone, add it to My Voices)"},
    "george_m":  {"gender": "male",   "name": "George",  "id": "JBFqnCBsd6RMkjVDRZzb", "desc": "warm, deep, captivating male voice (romantic, friendly, storytelling)"},
    "brian_m":   {"gender": "male",   "name": "Brian",   "id": "nPczCjzI2devNBz1zQrb", "desc": "deep, resonant, calm male voice (business, negotiation, authority)"},
    "daniel_m":  {"gender": "male",   "name": "Daniel",  "id": "onwK4e9ZLuTAKqWW03F9", "desc": "steady, articulate, authoritative male voice (presentations, public speaking, exams)"},
    "eric_m":    {"gender": "male",   "name": "Eric",    "id": "cjVigY5qzO86Huf0OWal", "desc": "smooth, trustworthy, approachable male voice (interview, friendly)"},
}
# Per-voice calibration. The SAME plan (tags, stress, pauses, ending) goes to every voice; a voice may need its own technical settings because
# ElevenLabs voices react differently to the same instruction. Keys: stability (fixed value instead of the plan's), stability_max (never more creative than this),
# fall_tag (optional tag put before the last clause of a statement to help the voice land with a falling tone, e.g. "[gently]"), no_final_caps (do not write the last word in capitals).
# Override without code: VM_CAL_<VOICEKEY>_<SETTING>, e.g. VM_CAL_HEATHER_F_STABILITY=0.5   VM_CAL_HEATHER_F_FALL_TAG="[calmly]". Test every change with /voice-model/lab&voice=both.
VOICE_CAL = {
    "heather_f": {"stability_max": 0.5},
    "glen_m":    {"stability": 0.5, "similarity": 0.75},          # the settings of the client's own reference generation (stability 50, similarity 75, Eleven v4)
}


def _cal(voice_key, name, default=None, over=None):
    if over and name in over:
        return over[name]
    v = os.getenv(f"VM_CAL_{str(voice_key).upper()}_{name.upper()}")
    if v is not None and v != "":
        try:
            return float(v) if name in ("stability", "stability_max", "similarity") else (v.lower() in ("1", "true", "yes") if name == "no_final_caps" else v)
        except ValueError:
            return default
    return VOICE_CAL.get(voice_key, {}).get(name, default)


# Heather is a Voice Library voice: open https://elevenlabs.io/voices/plP9aw1rizYgjFfuvLQ7 and click "Add to my voices" (once) so your API key can use her.

# Not used in production. They only appear on /voice-model/samples so they can be listened to and compared.
# To use one, add it to VOICES (and to voice_approved.json) after listening. You can also test ANY voice from the ElevenLabs Voice Library
# on the samples page with  &ids=<voice id>,<voice id>.
CANDIDATES = {
    "lily_f":    {"gender": "female", "name": "Lily",    "id": "pFZP5JQG7iQjIQuC4Bku", "desc": "warm, velvety, elegant female voice (the previous female voice)"},
    "matilda_f": {"gender": "female", "name": "Matilda", "id": "XrExE9yKIg1WjnnlVkGX", "desc": "warm, professional female voice"},
    "sarah_f":   {"gender": "female", "name": "Sarah",   "id": "EXAVITQu4vr4xnSDxMaL", "desc": "soft, warm female voice"},
    "laura_f":   {"gender": "female", "name": "Laura",   "id": "FGY2WhTYpPnrIDTdsKH5", "desc": "upbeat, expressive female voice"},
    "roger_m":   {"gender": "male",   "name": "Roger",   "id": "CwhRBWXzGAHq8TQ4Fs17", "desc": "laid-back, resonant male voice"},
    "chris_m":   {"gender": "male",   "name": "Chris",   "id": "iP95p4xoKVk53GoZ742B", "desc": "charming, down-to-earth male voice"},
    "will_m":    {"gender": "male",   "name": "Will",    "id": "bIHbv24MWmeRgasZH58o", "desc": "relaxed, friendly male voice"},
    "bill_m":    {"gender": "male",   "name": "Bill",    "id": "pqHfZKP75CvOlQylNhV4", "desc": "wise, mature male voice"},
}

# Communication contexts (client table). f / m = voice used when the user asks for a female / male voice.
# intensity / pitch (pitch variation) / tempo are the BASE delivery; the AI adjusts them for the exact sentence.
# speed = base speaking speed on the standard model (1.0 = normal). Slower on purpose: romantic and business were too fast.
def _c(label, delivery, intensity, tempo, pitch, tag, f, m, speed=0.90, public=True):
    return {"label": label, "delivery": delivery, "intensity": intensity, "tempo": tempo, "pitch": pitch, "tag": tag, "f": f, "m": m, "speed": speed, "public": public}


CONTEXTS = {
    "business":     _c("Business meeting",      "Confident, decisive, natural and connected",              0.55, "medium", 0.40, "[confidently]", "heather_f", "brian_m",  speed=0.92),
    "presentation": _c("Executive presentation", "Engaging, expressive, authoritative and rhythmically varied", 0.60, "medium", 0.60, "[confidently]", "heather_f", "daniel_m", speed=0.93),
    "interview":    _c("Job interview",         "Composed, articulate and conversational",                  0.50, "medium", 0.45, "[calmly]",      "heather_f", "eric_m",   speed=0.93),
    "romantic":     _c("Romantic date",         "Warm, intimate, relaxed and flowing",                      0.35, "medium", 0.45, "[warmly]",      "heather_f", "glen_m",   speed=0.92),
    "negotiation":  _c("Negotiation",           "Composed, persuasive, controlled",                         0.35, "medium", 0.30, "[calmly]",      "heather_f", "brian_m",  speed=0.92),
    "friendly":     _c("Friendly conversation", "Natural, spontaneous, expressive",                         0.60, "medium", 0.65, "[warmly]",      "heather_f", "george_m", speed=0.95),
    "ielts":        _c("IELTS speaking",        "Fluent, articulate, conversational",                       0.50, "medium", 0.50, "[calmly]",      "heather_f", "daniel_m", speed=0.93),
    "public":       _c("Public speaking",       "Inspiring, dynamic, compelling",                           0.70, "medium", 0.70, "[confidently]", "heather_f", "daniel_m", speed=0.93),
    "general":      _c("Natural conversation",  "Natural, confident, conversational",                       0.45, "medium", 0.40, "[calmly]",      "heather_f", "eric_m",   speed=0.92, public=False),
}

# Business-style speech uses a BRIEF pause (a comma) where intimate speech uses "..." (v4 reads "..." as a long pause). VM_PAUSE_BRIEF=ellipsis switches back.
BRIEF_PAUSE = {"business", "presentation", "interview", "negotiation", "public", "ielts"}

# Reference performances (client benchmarks). The intelligence must reproduce these principles on unfamiliar sentences.
BENCHMARKS = [
    {"context": "romantic", "text": "I was hoping to see you again tonight.", "reference": "[warmly] [softly] I was... HOPING to see you again tonight.",
     "brief": "Soft, warm, velvety, intimate, unhurried; one subtle pause; gentle falling ending."},
    {"context": "business", "text": "I have an idea to get us back on track.", "reference": "[confidently] I have an IDEA, to get us back on TRACK.",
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


class VmTopup(models.Base):
    """Extra characters bought by a subscriber (one row per Stripe checkout session, so crediting twice is impossible)."""
    __tablename__ = "vm_topup"
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    session_id = Column(String, unique=True, index=True)
    chars = Column(Integer, default=0)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class VmTopupUse(models.Base):
    """Top-up characters spent by one generation (deleted together with the generation if it fails)."""
    __tablename__ = "vm_topup_use"
    id = Column(Integer, primary_key=True)
    gen_id = Column(Integer, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    chars = Column(Integer, default=0)


for _t in (VmGen.__table__, VmSub.__table__, VmPref.__table__, VmTopup.__table__, VmTopupUse.__table__):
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


def _rate_ok(key, count=None, seconds=None):
    """In-memory sliding window (per process). Protects ElevenLabs from bursts of requests."""
    now, win = time.time(), seconds or CONFIG["rateLimit"]["seconds"]
    with _rate_lock:
        hits = [t for t in _rate.get(key, []) if now - t < win]
        if len(hits) >= (count or CONFIG["rateLimit"]["count"]):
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


_PACE_TAG = re.compile(r"slow|quick|fast|rapid|hurr|measured|unhurried", re.I)


def _clean_tags(tags, limit=2):
    """Tags are an emotional colour, not a stack: at most ONE tone tag ([warmly]) plus at most ONE action tag ([sighs]); never a pacing tag
    ([slowly]); no duplicates. Pace comes from the meaning, the stress and the rhythm, not from a tag."""
    tone = act = None
    for tg in tags or []:
        tg = str(tg).strip()
        if not re.fullmatch(r"\[[^\[\]]{2,28}\]", tg) or _PACE_TAG.search(tg):
            continue
        if re.fullmatch(r"\[[a-z]+ly\]", tg.lower()):
            tone = tone or tg
        else:
            act = act or tg
    return [x for x in (tone, act) if x][:limit]


# Version of the delivery rules. When it changes, every cached plan and every cached recording made by the older rules is deleted once.
PLAN_VER = "r8-2026-12-24"


def _purge_old_cache():
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        mark = os.path.join(CACHE_DIR, "plan_version.txt")
        if os.path.exists(mark) and Path(mark).read_text().strip() == PLAN_VER:
            return
        n = 0
        for f in os.listdir(CACHE_DIR):
            if re.match(r"^(i\d+_.*\.json|a_.*\.mp3)$", f):
                try:
                    os.remove(os.path.join(CACHE_DIR, f)); n += 1
                except OSError:
                    pass
        Path(mark).write_text(PLAN_VER)
        print(f"[voice-model] delivery rules {PLAN_VER}: removed {n} cached plans/recordings of the older rules")
    except Exception as e:
        print(f"[voice-model] cache purge skipped: {e}")


_purge_old_cache()


def _wordset(s):
    return {w for w in re.findall(r"[a-z']+", str(s).lower()) if w not in _STOP}


# Cue words per context: the communicative situation is recognised FIRST, then examples are taken from that situation only.
_CUES = {
    "romantic": "love tonight date kiss miss beautiful gorgeous hoping stay dinner heart darling babe cute smile hold touch evening together adore attracted flirt sweet romantic night see you again".split(),
    "business": "meeting project team deadline budget client report quarter revenue schedule plan track proposal results colleagues department strategy company manager".split(),
    "presentation": "today agenda slide audience present welcome introduce overview ladies gentlemen everyone summary launch vision".split(),
    "interview": "experience role position skills strengths hired candidate career interview resume qualified join opportunity worked background".split(),
    "negotiation": "offer price terms deal contract discount agreement accept counter cost payment compromise rate".split(),
    "friendly": "hey buddy dude lol weekend party fun coffee funny friend guys hang".split(),
    "ielts": "ielts examiner describe hometown hobby opinion topic believe country usually".split(),
    "public": "believe change together future audience speech nation people freedom inspire rise movement".split(),
}


def _guess_contexts(text):
    """Ranked contexts for a sentence (by cue words). Returns [] when nothing in the sentence points to a particular situation."""
    tl = " " + re.sub(r"[^a-z' ]", " ", str(text).lower()) + " "
    sc = {}
    for c, cues in _CUES.items():
        n = sum(1 for w in cues if (f" {w} " in tl))
        if n:
            sc[c] = n
    return [c for c, _ in sorted(sc.items(), key=lambda kv: -kv[1])]


def _pick_examples(text, ctx):
    """Retrieval: the communicative context and intention come first, then the most relevant annotated examples OF THAT CONTEXT.
    Forced context -> 4 from it. Auto -> the likely context (by cue words) gives 3 and the runner-up 1; with no clear cue, the general mix (1 per context)."""
    ex = _knowledge()["examples"]
    tw = _wordset(text)

    def score(e):
        return len(tw & _wordset(e.get("sentence", "")))

    def top(c, n):
        return sorted((e for e in ex if e.get("context") == c), key=lambda e: -score(e))[:n]

    if ctx in CONTEXTS:
        return top(ctx, 4)
    ranked = _guess_contexts(text)
    if ranked:
        return top(ranked[0], 3) + (top(ranked[1], 1) if len(ranked) > 1 else [])
    out = []
    for c in CONTEXTS:
        out += top(c, 1)
    return out


def _example_text(e):
    """The ElevenLabs instruction of an annotated example: tags + the performance score (CAPITALS = stress, ... = pause), arrows removed."""
    tags = " ".join(_clean_tags(_TAG_RE.findall(str(e.get("tags") or CONTEXTS.get(e.get("context"), CONTEXTS["general"])["tag"]))))
    perf = str(e.get("performance", ""))
    if e.get("context") in BRIEF_PAUSE and os.getenv("VM_PAUSE_BRIEF", "comma") != "ellipsis":
        perf = perf.replace("…", ",")
    perf = perf.replace("…", "...").replace("↘", "").replace("↗", "").replace("↓", "").replace("↑", "").strip()
    return f"{tags} {perf}".strip()


def _fmt_example(e):
    j = lambda v: ", ".join(v) if isinstance(v, list) and v else "none"
    return (f'- "{e.get("sentence")}" -> context: {e.get("context")}; intention: {e.get("intention")}; tone: {e.get("tone")}; tempo: {"natural" if e.get("tempo") == "slow" and e.get("context") == "romantic" else e.get("tempo")}; '
            f'stress: {j(e.get("stress"))}; pause after: {j(e.get("pauses"))}; ending: {e.get("ending")}; text: "{_example_text(e)}"')


# ═════════════════════════════════════ APPROVED VOICES ═════════════════════════════════════
def _approved():
    """Voice keys that may be used. voice_approved.json = {"approved": ["heather_f", ...]}; without the file every voice in VOICES is approved."""
    try:
        data = json.loads(Path(APPROVED_PATH).read_text(encoding="utf-8"))
        keys = [k for k in (data.get("approved") or []) if k in VOICES]
        if keys and "glen_m" not in keys and os.getenv("VM_GLEN", "1") != "0":
            keys.append("glen_m")                              # the romantic male voice is part of the product (VM_GLEN=0 removes it)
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
    if ctxkey == "romantic" and want == "male" and "glen_m" in ok:
        return "glen_m"                                        # the dedicated romantic male voice
    if voice and VOICES[voice]["gender"] == want:
        return voice
    p = CONTEXTS[ctxkey]
    pref = p["f"] if want == "female" else p["m"]
    if pref in ok:
        return pref
    same = [k for k in ok if VOICES[k]["gender"] == want]
    return same[0] if same else ok[0]


# ═════════════════════════════════════ INTERPRETATION LAYER (small model + book knowledge) ═════════════════════════════════════
def _expressive(model):
    """Models that read audio tags, capitals and "..." as performance directions (Eleven v3, v4, v4 turbo)."""
    return str(model).startswith("eleven_v")


def _static_prompt():
    """The fixed part of the prompt (playbook, contexts, voices, rules, output format). It is identical on every request and comes FIRST,
    so OpenAI's automatic prompt caching can reuse it (faster and cheaper). Only the short part after it changes per sentence."""
    kb = _knowledge()
    ctxlist = "\n".join(f'- "{k}" ({v["label"]}): desired vocal impression = {v["delivery"]}; typical tags: {v["tag"]}' for k, v in CONTEXTS.items() if v["public"])
    voices = "\n".join(f'- {k}: {VOICES[k]["desc"]}' for k in _approved())
    return f"""You are the speech-modelling intelligence of Voice Control AI. You apply the Voice Control Method of Sevil Velsha
(her book "Voice Control") to decide HOW a sentence should be delivered, and you write the exact instruction that the ElevenLabs voice will perform.
You do not just read words: you direct a performance.

KNOWLEDGE BASE (apply these principles):
{kb["playbook"]}

COMMUNICATION CONTEXTS (choose one and follow its desired vocal impression):
{ctxlist}
- "general": use when the context is unclear: natural, confident, conversational.

VOICES:
{voices}

HOW TO DECIDE
1. Identify the communicative context and the intention FIRST (the examples below come from the context that looks most likely; ignore an example whose situation differs from yours), then analyse the vocabulary, the meaning and the emotion.
2. Every delivery decision depends on the communicative intention, the semantic structure and the emotional expression. Sentence length alone never decides anything.
3. Decide: the context, the intention, the emotional tone, the words that need logical stress, where a pause helps and how long, the pitch movement, the terminal intonation (ending), and the tempo, rhythm and energy.
4. COORDINATE everything from the one intention. THREE INDEPENDENT MECHANISMS: logical stress (which word is important), pitch movement (the melody and where it lands) and pauses (a break between thoughts). A pause is NEVER a substitute for intonation: create expressiveness with pitch variation, logical stress, rhythm and the length of the key syllable, and keep the speech connected and flowing. Confident or authoritative intention: one firm tag, falling ending, no sighs or breath. Intimate or vulnerable intention: one soft tag, at most one breath or sigh tag ([sighs], [exhales]) and only when this sentence truly calls for it, and the ending still FALLS gently. A statement ALWAYS ends falling, in every context and for every voice.
4c. TEMPO: natural conversational tempo is the DEFAULT for every context, romantic included. Romantic is NOT slow: it is warm, intimate, relaxed and flowing. Choose "slow" only when the meaning itself needs it (a weighty confession), never as a style. Never stack [warmly] [softly] [slowly].
4d. ROMANTIC INTENTIONS (decide which one this sentence is; each sounds different): admiration = warm, open, a little lift on the quality praised; playful teasing = light, smiling, quicker rhythm, [playfully]; attraction = low, close, relaxed, [warmly]; tenderness = soft and gentle, [softly], a breath ([exhales]) only if it is truly tender; anticipation = expectant, a lift before the key word then a gentle landing; vulnerability = honest, a little hesitant, [sighs] only if the sentence confesses something; quiet confidence = calm, unhurried, certain, [calmly], no breath. VARY the choice: most romantic sentences need ONE tag and no sigh; never use the same sigh or breath in every sentence.
4a. INTONATION GROUPS first. Divide the sentence into meaningful intonation (thought) groups, as a speaker would phrase it. Words that are grammatically or semantically connected stay in ONE group: subject + verb, auxiliary + verb, "to" + verb, article/adjective + noun, preposition + its noun, a short verb + object. Most short sentences are a single group; a longer sentence has two or three at most. Each group has ONE nuclear word (where the pitch lands) and a nuclear tone chosen from the communicative intention: statements and confident delivery fall; intimate delivery falls gently; a real question rises; a list item or an unfinished thought may rise or fall-rise; the LAST group of a statement always falls. A pause may exist ONLY between two groups, never inside one, and only when it helps the meaning or the feeling. The groups must contain exactly the customer's words in order.
4b. Pause rules (hard): never after the first word of the sentence, never after a pronoun, article, auxiliary or preposition in a business-type context, never in the last two words. A pause separates thought groups ("I have a PLAN, to save this PROJECT."), it never cuts one ("I... have a plan").
5. Avoid unnecessary pauses, excessive emphasis, excessive capital letters, a mechanical rhythm and a rising ending that is not a real question. Most sentences need 0 or 1 pauses and 1 or 2 stressed words (never more than 2). If you are unsure, use no pause: connected speech is the default.

HOW TO WRITE THE "text" INSTRUCTION (ElevenLabs expressive model)
- Keep every word of the customer's sentence, in the same order. Never add, remove or change a word. Do not add dashes or other punctuation, and no comma except the single brief-pause comma described below.
- Start with one audio tag, or two at most (one tone tag such as [warmly] plus, only if justified, one action tag such as [sighs]). Never a pacing tag ([slowly], [quickly]) and never several tone tags in a row. Tags go at the very start only.
- Write the words that need logical stress in CAPITALS (usually one or two, three at most). Never capitalise small words.
- Write a pause attached to the word before it, only between two intonation groups, only where the meaning needs it, and never between subject and verb, auxiliary and main verb, verb and object, preposition and its object, adjective and noun, or "to" and its verb. Use a single comma for a light pause. Use "..." ONLY for one intentional, expressive pause (romantic or dramatic delivery), never as a general comma. Never turn the sentence's own commas into "...".
- Business and authority sound natural, determined and connected: never soft, whispery or metallic. Soft tags ([softly], [whispers]) are for intimate or tender delivery only.
- The sentence keeps its own final punctuation (a full stop for a statement, a question mark only for a real question).
- Example. Customer: I was hoping to see you again tonight.  text: "[warmly] I was HOPING to see you again tonight."
- Example. Customer: I have an idea to get us back on track.  text: "[confidently] I have an IDEA, to get us back on TRACK."

Return ONLY valid JSON:
{{
 "context": one of {json.dumps([k for k, v in CONTEXTS.items() if v["public"]] + ["general"])},
 "intention": "what the speaker wants to achieve (3-6 words)",
 "emotion": "one or two words",
 "voice": one of {json.dumps(_approved())},
 "intensity": number 0.0-1.0 (vocal energy: 0 = very calm, 1 = very expressive),
 "tempo": "slow" | "medium" | "fast",
 "pitch_variation": number 0.0-1.0 (0 = flat and controlled, 1 = very melodic),
 "pitch_movement": "where the pitch lifts and where it lands, in a few words",
 "groups": [ {{"words": "the exact words of one intonation group", "nuclear": "its nuclear (most important) word", "tone": "fall" | "rise" | "fall-rise" | "level"}} ],
 "ending": "falling" | "rising" | "level",
 "text": the instruction written as described above
}}"""


def _dynamic_prompt(text, ctx, vc):
    ctxrule = f'The context is FIXED by the user: "{ctx}". Use it.' if ctx in CONTEXTS else 'If the context is unclear, use "general".'
    voicerule = {"female": "The speaker is FEMALE: choose only a female voice. Ideal character: warm, soft, expressive, feminine, natural, emotionally engaging.",
                 "male": "The speaker is MALE: choose only a male voice. Ideal character: deep, soft, warm, confident, masculine, natural, intimate."}.get(vc, "The plan must not depend on the voice: the same sentence and context will be performed by a female or a male voice, so decide the plan only from the communicative intention, the meaning and the emotion.")
    if vc in ("female", "male"):
        voicerule += "\nThe voice is the speaker's own voice (the listener may be anyone); never switch the gender the user chose."
    examples = "\n".join(_fmt_example(e) for e in _pick_examples(text, ctx))
    return f"""{ctxrule}
{voicerule}

ANNOTATED EXAMPLES (the last item of each is the instruction that was sent to ElevenLabs):
{examples}

Sentence: {json.dumps(text)}"""


def _fallback(ctx, vc):
    key = ctx if ctx in CONTEXTS else "general"
    p = CONTEXTS[key]
    return {"context": key, "intention": "be understood", "emotion": "confident", "voice": p["m"] if vc == "male" else p["f"],
            "intensity": p["intensity"], "tempo": p["tempo"], "pitch_variation": p["pitch"], "pitch_movement": "", "stress": [], "pauses": [],
            "ending": "falling", "text": ""}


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


_TAG_RE = re.compile(r"\[[^\[\]]{2,28}\]")
_WEAK = set("the a an and or but to of in on at for with from by is are was were be been am as if so".split())          # small words are never stressed


def _parse_text(words, ai_text):
    """Reads the instruction the AI wrote. It is accepted only if it contains exactly the customer's words in the same order.
    Returns (tags, stress word indexes, pause word indexes) or None. Nothing the AI wrote is sent as it is: the final text is rebuilt from the
    customer's own words, so no word, comma or dash can be added or lost."""
    s = str(ai_text or "").strip()
    lead = re.match(r"^(?:\s*\[[^\[\]]{2,28}\])+", s)
    tags = _TAG_RE.findall(lead.group(0)) if lead else []
    body = _TAG_RE.sub(" ", s[lead.end():] if lead else s)
    toks, pause_marks, ell = [], set(), set()
    for tok in body.split():
        if not re.search(r"[A-Za-z0-9]", tok):
            if toks and ("." in tok or "…" in tok):
                pause_marks.add(len(toks) - 1)          # a lone "..." belongs to the word before it
                ell.add(len(toks) - 1)
            continue
        toks.append(tok)
    if len(toks) != len(words) or any(_nw(a) != _nw(b) for a, b in zip(toks, words)):
        return None
    stress, pauses = [], []
    for i, (a, w) in enumerate(zip(toks, words)):
        core = re.sub(r"[^A-Za-z']", "", a)
        wcore = re.sub(r"[^A-Za-z']", "", w)
        if len(core) > 1 and core.isupper() and not wcore.isupper() and _nw(w) not in _WEAK:
            stress.append(i)
        if (a.endswith("...") or a.endswith("…") or i in pause_marks or (a.endswith(",") and not w.endswith(","))) and i < len(words) - 1:
            pauses.append(i)
            if a.endswith("...") or a.endswith("…"):
                ell.add(i)
    return tags[:3], stress, pauses, ell


_NO_PAUSE_AFTER = set("""i you he she it we they me him her us them my your his its our their this that these those a an the and or but so if as of to in on at for with from by
is are was were be been am do does did have has had will would can could should shall may might must not no""".split())


_NO_PAUSE_BEFORE = set("of 's not than as".split())          # words that belong to the word before them


# A pause may only come BEFORE one of these (the start of a new clause or phrase), or after the customer's own punctuation.
# That keeps connected speech intact: never subject|verb, auxiliary|main verb, verb|object, preposition|object, adjective|noun, "to"|verb.
_PAUSE_BEFORE_OK = set("""and but so because when while if that which who whom whose where though although unless until before after since to for with without about
then yet or however instead in on at by from during over under into through across around""".split())


def _sane_pauses(words, ps, key):
    """The one rule set for pauses, for every voice and every sentence. A pause is a break between thought groups, never inside one:
    - only where a new clause or phrase begins (_PAUSE_BEFORE_OK) or after punctuation the customer typed;
    - never after a pronoun, auxiliary, article, preposition or "to" (so never subject|verb, auxiliary|verb, verb|object, preposition|object, adjective|noun, to|verb);
    - never after the FIRST word and never within the last two words (it would lift the ending);
    - at least two words between two pauses. Returns the accepted word indexes."""
    out = []
    for i in sorted(set(ps)):
        if not (1 <= i <= len(words) - 3):
            continue
        w = _nw(words[i])
        nxt = _nw(words[i + 1])
        if nxt in _NO_PAUSE_BEFORE or w in _NO_PAUSE_AFTER:
            continue                                         # grammatically bound words are never separated
        if not (str(words[i]).rstrip().endswith((",", ";", ":")) or nxt in _PAUSE_BEFORE_OK):
            continue
        if out and i - out[-1] < 3:
            continue
        out.append(i)
    return out


def _parse_groups(words, groups):
    """The AI's intonation groups (thought groups). Accepted only if together they contain exactly the customer's words in order.
    Returns [{start, end, nuclear (word index), tone}] or None."""
    if not isinstance(groups, list) or not groups or len(groups) > 6:
        return None
    out, pos = [], 0
    for g in groups:
        if not isinstance(g, dict):
            return None
        gw = str(g.get("words") or "").split()
        if not gw or pos + len(gw) > len(words) or any(_nw(a) != _nw(b) for a, b in zip(gw, words[pos:pos + len(gw)])):
            return None
        start, end = pos, pos + len(gw) - 1
        nuc = None
        n = _nw(str(g.get("nuclear") or "").split()[0]) if str(g.get("nuclear") or "").split() else ""
        for i in range(start, end + 1):
            if n and _nw(words[i]) == n:
                nuc = i
        tone = g.get("tone") if g.get("tone") in ("fall", "rise", "fall-rise", "level") else "fall"
        out.append({"start": start, "end": end, "nuclear": nuc, "tone": tone})
        pos += len(gw)
    return out if pos == len(words) else None


_TEMPO_WORDS = {"slow": "Relaxed and measured", "medium": "Natural and steady", "fast": "Brisk and energetic"}


def _findings(d, words, kb_n=0):
    """What the analysis found, in plain words, for the page's "visible intelligence" panel (real data from this sentence's plan)."""
    ctxl = CONTEXTS.get(d.get("context"), CONTEXTS["general"])["label"]
    tone = str(d.get("emotion") or "").strip()
    inten = float(d.get("intensity", 0.45))
    st = [words[i].strip(".,!?;:\"'") for i in (d.get("stress") or []) if isinstance(i, int) and 0 <= i < len(words)]
    ending = d.get("ending")
    if ending == "rising":
        into = "Rising question tone"
    elif ending == "level":
        into = "Level, controlled ending"
    else:
        into = "Gentle falling melody" if inten < 0.45 else "Confident falling ending"
    ps = [words[q["after_word"]].strip(".,!?;:\"'") for q in (d.get("pauses") or []) if 0 <= q.get("after_word", -1) < len(words)]
    out = [{"k": "context", "label": "Context", "value": ctxl},
           {"k": "tone", "label": "Emotional tone", "value": (tone.capitalize() if tone else "Natural") + (f" · {d['intention']}" if d.get("intention") else "")},
           {"k": "stress", "label": "Logical stress", "value": ", ".join(st) if st else "Natural, even stress"},
           {"k": "intonation", "label": "Intonation", "value": into},
           {"k": "pauses", "label": "Pauses", "value": ("Short pause after “" + "”, “".join(ps) + "”") if ps else "No unnecessary pauses"},
           {"k": "tempo", "label": "Tempo", "value": _TEMPO_WORDS.get(d.get("tempo"), "Natural and steady")}]
    if kb_n:
        out.append({"k": "knowledge", "label": "Voice Control knowledge", "value": f"{kb_n} annotated examples consulted"})
    return out


def _finish(d, ctx, vc, text=""):
    """Validates the model's answer and blends it with the context profile. The instruction text is parsed back into stress words, pauses and tags;
    pauses and stress are NOT limited by sentence length: the intelligence decides them from intention and meaning."""
    key = ctx if ctx in CONTEXTS else (d.get("context") if d.get("context") in CONTEXTS else "general")
    p = CONTEXTS[key]
    d["context"] = key
    d["voice"] = _choose_voice(d.get("voice"), vc, key)
    d["intensity"] = round(0.5 * p["intensity"] + 0.5 * _num(d, "intensity", p["intensity"]), 2)
    d["pitch_variation"] = round(0.5 * p["pitch"] + 0.5 * _num(d, "pitch_variation", p["pitch"]), 2)
    if d.get("tempo") not in ("slow", "medium", "fast"):
        d["tempo"] = p["tempo"]
    words = text.split(" ") if text else []
    parsed = _parse_text(words, d.get("text")) if (words and d.get("text")) else None
    d["text_ok"] = parsed is not None
    groups = _parse_groups(words, d.get("groups")) if words else None
    cuts = {g["end"] for g in groups[:-1]} if groups else set()         # pauses may only fall between valid intonation groups; no valid groups = no added pauses
    if parsed:
        tags, st, ps, ell = parsed
        if not st and groups:
            st = [g["nuclear"] for g in groups if g["nuclear"] is not None and _nw(words[g["nuclear"]]) not in _WEAK][:2]
        d["stress"] = st[:2]
        ok = [i for i in _sane_pauses(words, ps, key) if i in cuts]
        d["pauses"] = [{"after_word": i, "length": ("medium" if (i in ell and key not in BRIEF_PAUSE) else "short")} for i in ok[:2]]   # "..." only when the AI chose an expressive pause; otherwise a light comma
    else:                                                     # the AI's text did not keep the words: fall back to the separate fields if present
        tags, st, ps = [], [], []
        for x in (d.get("stress") or [])[:6]:
            for tok in ([x] if isinstance(x, int) else str(x).split()):
                try:
                    i = _find_word(words, tok)
                except Exception:
                    i = None
                if i is not None and i not in st:
                    st.append(i)
        d["stress"] = st[:2]
        for q in (d.get("pauses") or [])[:4]:
            try:
                i = _find_word(words, q.get("after_word"))
            except Exception:
                i = None
            if i is not None and i < len(words) - 1 and all(i != x["after_word"] for x in ps):
                ps.append({"after_word": i, "length": q.get("length") if q.get("length") in ("short", "medium", "long") else "medium"})
        keep = {i for i in _sane_pauses(words, [x["after_word"] for x in ps], key) if i in cuts}
        d["pauses"] = [x for x in ps if x["after_word"] in keep][:2]
        tags = _TAG_RE.findall(str(d.get("tag") or ""))
    d["tags"] = _clean_tags(tags or _TAG_RE.findall(p["tag"])) or _TAG_RE.findall(p["tag"])[:1]
    if d.get("ending") not in ("falling", "rising", "level"):
        d["ending"] = "falling"
    if d["ending"] == "rising" and not text.rstrip().endswith("?"):
        d["ending"] = "falling"                              # a rising ending only for a real question
    if groups:
        d["groups"] = [{"text": " ".join(words[g["start"]:g["end"] + 1]), "nuclear": words[g["nuclear"]].strip(".,!?;:\"'") if g["nuclear"] is not None else "", "tone": g["tone"]} for g in groups]
        if d["ending"] != "rising":
            d["groups"][-1]["tone"] = "fall"                   # a statement always lands falling
    else:
        d["groups"] = []
    d["performance"] = _perf(words, d)
    d["pitch_movement"] = str(d.get("pitch_movement") or "")[:120]
    d.pop("text", None)
    d.pop("tag", None)
    return d


def _interpret(text, ctx="auto", vc="auto"):
    """Returns (interpretation dict, tokens used). The delivery plan (context, intention, tags, stress, pauses, ending) is decided ONCE per sentence and context,
    independently of the voice, so a female and a male voice always receive the same communicative plan. Only the voice itself is chosen by gender afterwards."""
    d, tokens = _plan_core(text, ctx)
    d = dict(d)
    d["voice"] = _choose_voice(d.get("voice"), vc, d.get("context", "general"))
    return d, tokens


def _plan_core(text, ctx):
    vc = "auto"
    kb = _knowledge()
    path = os.path.join(CACHE_DIR, "i8_" + _hash(f"{PLAN_VER}|{kb['ver']}|{','.join(_approved())}|{text}|{ctx}") + ".json")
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
        body = {"model": CONFIG["interpreter"], "temperature": 0.3, "max_tokens": 420, "response_format": {"type": "json_object"},
                "messages": [{"role": "system", "content": _static_prompt()}, {"role": "user", "content": _dynamic_prompt(text, ctx, vc)}]}
        r = _client().post("https://api.openai.com/v1/chat/completions", headers={"Authorization": f"Bearer {key}"}, json=body, timeout=25)
        if r.status_code >= 300:
            print(f"[voice-model] interpret http {r.status_code}")
            return _finish(_fallback(ctx, vc), ctx, vc, text), 0
        j = r.json()
        raw = json.loads(j["choices"][0]["message"]["content"])
        d = _finish(raw, ctx, vc, text)
        try:
            d["kb_n"] = len(_pick_examples(text, ctx))
        except Exception:
            d["kb_n"] = 0
        if not d.get("text_ok"):
            print(f"[voice-model] the AI's instruction did not keep the customer's words, used the separate fields: {str(raw.get('text'))[:160]!r}")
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
    """Turns the interpretation into (text for ElevenLabs, voice_settings). The sentence goes out as ONE request and the WORDS never change.
    Expressive models (v3, v4): audio tags + CAPITALS for stress + "..." for pauses + the sentence's own punctuation.
    Standard model (v2): <break> for pauses and a speaking speed."""
    words = text.split(" ")
    expr = _expressive(model)
    v4 = str(model).startswith("eleven_v4")
    pause = {}
    for q in (interp.get("pauses") or [])[:3]:
        try:
            i = int(q.get("after_word"))
        except Exception:
            continue
        if 0 <= i < len(words) - 1:
            pause[i] = {"short": 0.3, "medium": 0.5, "long": 0.8}.get(q.get("length"), 0.5)
    stress = {i for i in (interp.get("stress") or []) if isinstance(i, int) and 0 <= i < len(words)}
    caps = expr and os.getenv("VM_STRESS_CAPS", "1") != "0"
    out = []
    for i, w in enumerate(words):
        out.append(w.upper() if (caps and i in stress and len(w.strip(".,!?;:'\"")) > 1) else w)
        if i in pause:
            if expr:
                if not w.rstrip().endswith((",", ".", "…", "!", "?", ";", ":")):
                    expressive = pause[i] > 0.3 and interp.get("context") not in BRIEF_PAUSE or os.getenv("VM_PAUSE_BRIEF", "comma") == "ellipsis"
                    out[-1] = out[-1] + ("..." if expressive else ",")     # a light comma by default; "..." only for an intentional, expressive pause
            else:
                out.append(f'<break time="{pause[i]:.1f}s" />')
    vk = interp.get("voice")
    ov = interp.get("_cal")
    if expr and _cal(vk, "no_final_caps", False, ov) and out:
        out[-1] = words[-1]
    ftag = str(_cal(vk, "fall_tag", "", ov) or "").strip() if (expr and interp.get("ending") in ("falling", "level") and not text.rstrip().endswith("?")) else ""
    if ftag and re.fullmatch(r"\[[^\[\]]{2,28}\]", ftag) and len(out) >= 5:
        out.insert(len(out) - 2, ftag)                     # optional landing cue before the last two words (off unless set for this voice)
    shaped = " ".join(out)
    if os.getenv("VM_END_PUNCT", "1") != "0" and interp.get("ending") in ("falling", "level") and shaped and shaped[-1] not in ".!?…":
        shaped += "."          # a statement with no final punctuation: a full stop lets the voice land (punctuation only, no word changes)
    if expr and os.getenv("VM_TAGS", "1") != "0":
        tags = " ".join(_clean_tags(interp.get("tags") or _TAG_RE.findall(str(interp.get("tag") or ""))) or ["[calmly]"])
        shaped = f"{tags} {shaped}"
    inten = float(interp.get("intensity", 0.45))
    pitch = float(interp.get("pitch_variation", 0.45))
    if expr:
        mix = (inten + pitch) / 2
        stability = 0.0 if mix > 0.66 else 0.5            # expressive models accept 0.0 (creative) / 0.5 (natural) / 1.0 (robust); 1.0 hides the tags
        vk = interp.get("voice")
        ov = interp.get("_cal")
        fixed, cap = _cal(vk, "stability", None, ov), _cal(vk, "stability_max", None, ov)
        if fixed is not None:
            stability = fixed
        elif cap is not None:
            stability = max(stability, cap)               # "stability_max" = the most expressive setting this voice may use (0.5 stops 0.0 on a voice that drifts upward)
        sim = _cal(vk, "similarity", 0.8, ov)
        settings = {"stability": stability, "similarity_boost": float(sim)}
        if not v4:                                        # Eleven v4 has no style or speed control
            settings.update(style=round(0.10 + 0.45 * inten, 2), use_speaker_boost=True)
        return shaped, settings
    stability = round(max(0.3, min(0.85, 0.80 - 0.45 * inten - 0.2 * (pitch - 0.5))), 2)
    base = CONTEXTS.get(interp.get("context"), CONTEXTS["general"])["speed"]
    adj = {"slow": -0.03, "fast": 0.04}.get(interp.get("tempo"), 0.0)
    try:
        scale = float(os.getenv("VM_SPEED_SCALE", "1.0"))
    except ValueError:
        scale = 1.0
    settings = {"stability": stability, "similarity_boost": 0.8, "style": round(0.10 + 0.45 * inten, 2), "use_speaker_boost": True,
                "speed": round(max(0.7, min(1.2, (base + adj) * scale)), 2)}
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
        raise _VoiceMissing(f"elevenlabs {r.status_code}: {r.text[:200]}  (a Voice Library voice such as Heather must first be added to your account: elevenlabs.io/voices/{voice} > Add to my voices)")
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
    return os.getenv("ELEVENLABS_MODEL", "eleven_v4")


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
                   "context": CONTEXTS[interp["context"]]["label"], "contextKey": interp["context"], "plan": interp, "timing": timing,
                   "findings": _findings(interp, text.split(" "), interp.get("kb_n", 0))}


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
            "context": CONTEXTS[interp["context"]]["label"], "contextKey": interp["context"], "plan": interp, "timing": {"analysisMs": a_ms},
            "findings": _findings(interp, text.split(" "), interp.get("kb_n", 0))}
    print(f"[voice-model] timing analysis={a_ms}ms (stream) analysis_tokens={tokens} model={model}")
    if os.path.exists(path):
        with open(path, "rb") as f:
            info.update(cached=True, credits=0.0, cost=round(tokens * 0.0000004, 6))
            return None, f.read(), info
    req = {"text": shaped, "voice": vid, "model": model, "settings": settings, "exp": int(time.time()) + STREAM_TTL}
    return req, None, info


def _stream_payload(req, gen_id, info, **extra):
    req = dict(req, g=gen_id)
    return dict({"stream": "/voice-model/stream?t=" + _sign(req), "mime": "audio/mpeg", "emotion": info.get("emotion"), "context": info.get("context"), "contextKey": info.get("contextKey"),
                 "timing": info.get("timing"), "findings": info.get("findings")}, **extra)


def _opts(context, voice):
    c = str(context or "auto").lower()
    v = str(voice or "auto").lower()
    return (c if (c in CONTEXTS and CONTEXTS[c]["public"]) else "auto"), (v if v in ("female", "male") else "female")      # no voice chosen = the default female coach voice; a missing voice never blocks audio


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


# ═══════════════════════════════════════ EMAILS (Resend, through email_service.py; background, once per event) ═══════════════════════════════════════
def _email_module():
    for name in ("email_service", "services.email_service", "routes.email_service"):
        try:
            return __import__(name, fromlist=["x"])
        except ImportError:
            continue
    return None


_PRICES = {"weekly": ("Weekly", "VM_PRICE_WEEKLY", "$4.99 / week"), "monthly": ("Monthly", "VM_PRICE_MONTHLY", "$9.99 / month")}


def _send_kind(es, u, db2, kind, kw):
    if kind == "welcome":
        return es.send_sait_welcome_email(u, db2, kw.get("sentence", ""))
    if kind == "free_used":
        return es.send_sait_free_used_email(u, db2)
    if kind == "sub":
        return es.send_sait_subscription_email(u, db2, kw["key"], kw["plan"], kw["price"], kw.get("renews", ""))
    if kind == "topup":
        return es.send_sait_topup_email(u, db2, kw["key"], kw["chars"], kw.get("price", ""))
    return False


@router.get("/emails")
def emails_check(secret: str = "", send: str = "", to: str = "", db: Session = Depends(get_db)):
    """Email diagnostics (protected by CRON_SECRET).  /voice-model/emails?secret=..   shows whether the email module and Resend are configured and the last Say It emails.
       /voice-model/emails?secret=..&send=welcome|free_used|sub|topup&to=<email of an existing user>   sends that email NOW (ignores 'already sent') and reports the exact error if it fails."""
    _need_secret(secret)
    es = _email_module()
    info = {"email_service_found": bool(es), "module": getattr(es, "__name__", None), "resend_key_set": bool(os.getenv("RESEND_API_KEY")),
            "from": getattr(es, "SAIT_FROM", None), "frontend_url": os.getenv("FRONTEND_URL"), "emails_enabled": os.getenv("VM_EMAILS", "1") != "0",
            "has_say_it_email_functions": bool(es and hasattr(es, "send_sait_welcome_email")), "email_service_file": getattr(es, "__file__", None)}
    try:
        rows = db.query(models.EmailLog).filter(models.EmailLog.email_type.like("sait_%")).order_by(models.EmailLog.id.desc()).limit(15).all()
        info["last_sait_emails"] = [{"user": r.user_id, "type": r.email_type, "status": r.status, "at": str(getattr(r, "sent_at", ""))} for r in rows]
        rows2 = db.query(models.EmailLog).order_by(models.EmailLog.id.desc()).limit(10).all()
        info["last_10_emails_of_any_kind"] = [{"user": r.user_id, "type": r.email_type, "status": r.status, "at": str(getattr(r, "sent_at", ""))} for r in rows2]
    except Exception as e:
        info["last_sait_emails"] = f"cannot read EmailLog: {e}"
    if send:
        if not es:
            info["result"] = "email_service.py not found: put it next to the other backend modules"
            return info
        u = db.query(models.User).filter(models.User.email == to.strip()).first()
        if not u:
            info["result"] = f"no user with email {to!r}"
            return info
        kw = {"sentence": "I was hoping to see you again tonight.", "key": f"test{int(time.time())}", "plan": "Monthly", "price": "$9.99 / month", "renews": "next month", "chars": 500}
        ok = _send_kind(es, u, db, send, kw)
        info["result"] = "sent" if ok else f"FAILED: {getattr(es, 'SAIT_LAST_ERROR', '') or 'unknown'}"
    return info


@router.post("/welcome")
def welcome_after_signup(user=Depends(get_current_user)):
    """Called by the Say It sign-up page right after an account is created: sends the Say It welcome email (once per person; repeats are skipped)."""
    _mail("welcome", user.id)
    return {"ok": True}


def _mail(kind, user_id, **kw):
    """Sends one Say It email in a background thread. Never blocks a request, never raises. The EmailLog table (email_service) is the 'already sent' record,
    so every event produces at most one email. VM_EMAILS=0 switches all of them off."""
    if os.getenv("VM_EMAILS", "1") == "0":
        return

    def work():
        try:
            es = _email_module()
            if es is None:
                print("[voice-model] email_service not found: email skipped")
                return
            with Session(engine) as db2:
                u = db2.query(models.User).filter(models.User.id == user_id).first()
                if not u or not u.email:
                    return
                etype = {"welcome": "sait_welcome", "free_used": "sait_free_used", "sub": f"sait_sub_{kw.get('key', '')}"[:40], "topup": f"sait_topup_{kw.get('key', '')}"[:40]}[kind]
                if es.sait_already_sent(db2, u.id, etype):
                    return
                ok = _send_kind(es, u, db2, kind, kw)
                print(f"[voice-model] email {kind} -> user {u.id}: {'sent' if ok else 'FAILED ' + str(getattr(es, 'SAIT_LAST_ERROR', ''))}")
        except Exception as e:
            print(f"[voice-model] email {kind}: {e}")

    threading.Thread(target=work, daemon=True).start()


def _mail_sub(user, row):
    try:
        label, env, default = _PRICES.get(row.plan, (str(row.plan or "Subscription").title(), "", "$0 / period"))
        amount, per = default.split(" / ")
        price = f"{os.getenv(env, amount) if env else amount} / {per}"
        renews = _aware(row.period_end).strftime("%B %d, %Y").replace(" 0", " ") if row.period_end else ""
        _mail("sub", user.id, key=str(row.sub_id or row.id)[-12:], plan=label, price=price, renews=renews)
    except Exception as e:
        print(f"[voice-model] email sub: {e}")


def _first_gen(db, user):
    try:
        return (db.query(func.count(VmGen.id)).filter(VmGen.user_id == user.id).scalar() or 0) <= 1
    except Exception:
        return False


def _payload(audio, info, **extra):
    return dict({"audio": base64.b64encode(audio).decode(), "mime": "audio/mpeg", "emotion": info.get("emotion"), "context": info.get("context"), "contextKey": info.get("contextKey"), "timing": info.get("timing"), "findings": info.get("findings")}, **extra)


# ═══════════════════════════════════════ FREE: 1 anonymous demo + 1 more after sign-up ═══════════════════════════════════════
class FreeIn(BaseModel):
    sentence: str
    context: Optional[str] = "auto"
    voice: Optional[str] = "auto"
    stream: Optional[bool] = False
    anon: Optional[str] = ""              # the browser's anonymous id: its demo sentence counts as the first free sentence
    fromCtx: Optional[str] = ""           # set when the user corrects the context of a sentence just heard: the correction is free


def _anon(a):
    a = str(a or "")
    return a if re.fullmatch(r"[A-Za-z0-9_-]{8,64}", a) else None


def _demo_used(db, anon):
    if not anon:
        return set()
    return {r[0] for r in db.query(VmGen.text_hash).filter(VmGen.kind == "demo", VmGen.anon == anon).all()}


def _free_used(db, user, anon=None):
    """Distinct free sentences of this account, plus the demo sentence the same browser heard before signing up."""
    mine = {r[0] for r in db.query(VmGen.text_hash).filter(VmGen.kind == "free", VmGen.user_id == user.id).all()}
    return mine | _demo_used(db, _anon(anon))


def _today():
    return _now().replace(hour=0, minute=0, second=0, microsecond=0)


def _site_cap(db):
    n = db.query(func.count(VmGen.id)).filter(VmGen.kind.in_(["free", "demo"]), VmGen.created_at >= _today()).scalar() or 0
    if n >= CONFIG["freeDailyGens"]:
        _err(503, "busy")


def _run(b, text, ctx, vc, check):
    """Analysis (+ streaming plan or the whole audio). Returns (stream request or None, audio or None, info)."""
    try:
        if b.stream:
            return _plan_stream(text, ctx, vc, check=check)
        audio, info = _produce(text, ctx, vc, check=check)
        return None, audio, info
    except HTTPException:
        raise
    except Exception as e:
        print(f"[voice-model] generation failed: {e}")
        _err(502, "unavailable")            # nothing is counted when generation fails


def _gen_row(info, **kw):
    return VmGen(chars=kw.pop("chars"), voice=info["voice"], model=info["model"], cached=info["cached"], credits=info["credits"],
                 llm_tokens=info["tokens"], cost_usd=info["cost"], **kw)


class DemoIn(BaseModel):
    sentence: str
    context: Optional[str] = "auto"
    voice: Optional[str] = "auto"
    stream: Optional[bool] = False
    anon: str = ""
    fromCtx: Optional[str] = ""


@router.post("/demo")
def demo(b: DemoIn, request: Request, db: Session = Depends(get_db)):
    """The first free sentence: no account, no email, no payment. One per browser (anonymous id), limited per IP and site-wide. Only a successful
    generation counts. The next sentence needs the normal sign-up (/free)."""
    anon = _anon(b.anon)
    if not anon:
        _err(400, "bad_request")
    text = _clean(b.sentence)
    ctx, vc = _opts(b.context, b.voice)
    ip = _ip(request)
    if not _rate_ok("anon:" + anon) or not _rate_ok("ip:" + ip):
        _err(429, "rate_limited")
    h = _hash(f"{text}|{ctx}")
    used = _demo_used(db, anon)
    prev = _opts(b.fromCtx, vc)[0]
    if b.fromCtx and prev != ctx and _hash(f"{text}|{prev}") in used:
        h = _hash(f"{text}|{prev}")                  # context correction of the demo sentence just heard: free
    if h not in used:
        if len(used) >= CONFIG["demoSentences"]:
            _err(401, "login_required")
        n = db.query(func.count(func.distinct(VmGen.anon))).filter(VmGen.kind == "demo", VmGen.ip == ip, VmGen.created_at >= _today()).scalar() or 0
        if n >= CONFIG["demoPerIpDay"]:
            _err(429, "ip_limit")
    _site_cap(db)
    req, audio, info = _run(b, text, ctx, vc, check=(h not in used))
    row = _gen_row(info, kind="demo", user_id=None, anon=anon, ip=ip, text_hash=h, chars=len(text), counted_chars=0)
    db.add(row)
    db.commit()
    left = max(0, CONFIG["demoSentences"] - len(used | {h}))
    if req:
        return _stream_payload(req, row.id, info, left=left, demo=True)
    return _payload(audio, info, left=left, demo=True)


@router.post("/free")
def free(b: FreeIn, request: Request, user=Depends(get_current_user), db: Session = Depends(get_db)):
    text = _clean(b.sentence)
    ctx, vc = _opts(b.context, b.voice)
    ip = _ip(request)
    if not _rate_ok(f"user:{user.id}") or not _rate_ok("ip:" + ip):
        _err(429, "rate_limited")
    h = _hash(f"{text}|{ctx}")
    used = _free_used(db, user, b.anon)
    prev = _opts(b.fromCtx, vc)[0]
    h_prev = _hash(f"{text}|{prev}") if b.fromCtx and prev != ctx else None
    correction = bool(h_prev and h_prev in used)         # same sentence, another context, right after hearing it: free
    if correction:
        h = h_prev
    if h not in used and len(used) >= CONFIG["freeSentences"]:
        _err(402, "free_used")
    if h not in used:
        others = db.query(func.count(func.distinct(VmGen.user_id))).filter(
            VmGen.kind == "free", VmGen.ip == ip, VmGen.created_at >= _today(), VmGen.user_id != user.id).scalar() or 0
        if others >= CONFIG["freeIpUsersPerDay"]:
            _err(429, "ip_limit")
    _site_cap(db)
    req, audio, info = _run(b, text, ctx, vc, check=(h not in used))
    row = _gen_row(info, kind="free", user_id=user.id, ip=ip, text_hash=h, chars=len(text), counted_chars=0)
    db.add(row)
    db.commit()
    _remember_voice(db, user, vc)
    left = max(0, CONFIG["freeSentences"] - len(used | {h}))
    if _first_gen(db, user):
        _mail("welcome", user.id, sentence=text)                     # first recording: welcome email
    if left == 0 and h not in used:
        _mail("free_used", user.id)                                   # both free sentences used: plans email
    if req:
        return _stream_payload(req, row.id, info, left=left)
    return _payload(audio, info, left=left)


class PrepIn(BaseModel):
    sentence: str
    context: Optional[str] = "auto"
    voice: Optional[str] = "auto"


@router.post("/prepare")
def prepare(b: PrepIn, request: Request):
    """Quietly analyses a sentence while the visitor is still on the page (after they stop typing), so the analysis is already done when they press
    Say It. It counts nothing and generates no audio; the result is cached. Limited per IP."""
    text = " ".join(str(b.sentence or "").split())
    if not text or len(text) > CONFIG["maxChars"] or not _rate_ok("prep:" + _ip(request), 24, 600):
        return {"ok": False}
    ctx, vc = _opts(b.context, b.voice)
    try:
        _interpret(text, ctx, vc)
    except Exception:
        return {"ok": False}
    return {"ok": True}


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


def _free_left(db, user, anon=None):
    return max(0, CONFIG["freeSentences"] - len(_free_used(db, user, anon)))


def _topup_pack():
    try:
        return max(1, int(os.getenv("VM_TOPUP_CHARS", "500")))
    except ValueError:
        return 500


def _topup_balance(db, user):
    bought = db.query(func.coalesce(func.sum(VmTopup.chars), 0)).filter(VmTopup.user_id == user.id).scalar() or 0
    spent = db.query(func.coalesce(func.sum(VmTopupUse.chars), 0)).filter(VmTopupUse.user_id == user.id).scalar() or 0
    return max(0, int(bought) - int(spent))


def _me(db, user, anon=None):
    row = _refresh(db, db.query(VmSub).filter(VmSub.user_id == user.id).first())
    act = _active(row)
    tomorrow = (_now() + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return {
        "userId": user.id, "email": user.email, "name": user.name, "subscribed": act,
        "plan": row.plan if row else None, "status": row.status if row else None,
        "renewsAt": int(_aware(row.period_end).timestamp() * 1000) if row and row.period_end else None,
        "cancelAtPeriodEnd": bool(row.cancel_at_period_end) if row else False,
        "usedToday": _used_today(db, user), "dailyLimit": CONFIG["dailyChars"], "resetsAt": int(tomorrow.timestamp() * 1000),
        "maxChars": CONFIG["maxChars"], "freeLeft": _free_left(db, user, anon), "voicePref": _voice_pref(db, user),
        "topupLeft": _topup_balance(db, user),
        "topup": {"chars": _topup_pack(), "price": os.getenv("VM_TOPUP_PRICE", "$2.99"), "link": os.getenv("VM_TOPUP_LINK", "")},
    }


@router.get("/me")
def me(anon: str = "", user=Depends(get_current_user), db: Session = Depends(get_db)):
    return _me(db, user, anon)


class TopupClaimIn(BaseModel):
    sessionId: str


@router.post("/topup/claim")
def topup_claim(b: TopupClaimIn, user=Depends(get_current_user), db: Session = Depends(get_db)):
    """Called when Stripe sends the subscriber back after buying extra characters. Credits the characters immediately, exactly once per payment."""
    sid = b.sessionId.strip()
    if db.query(VmTopup).filter(VmTopup.session_id == sid).first():
        return _me(db, user)                       # already credited
    try:
        cs = _stripe("GET", f"/checkout/sessions/{sid}")
        if cs.get("status") != "complete" or cs.get("payment_status") != "paid" or cs.get("mode") != "payment":
            _err(402, "not_paid")
        same_user = str(cs.get("client_reference_id") or "") == str(user.id)
        email = ((cs.get("customer_details") or {}).get("email") or cs.get("customer_email") or "").lower()
        if not same_user and email != (user.email or "").lower():
            _err(403, "not_yours")
        want = os.getenv("VM_TOPUP_PRICE_ID")
        qty = 0
        for it in _stripe("GET", f"/checkout/sessions/{sid}/line_items").get("data", []):
            if want and (it.get("price") or {}).get("id") != want:
                continue
            qty += int(it.get("quantity") or 1)
        if qty <= 0:
            _err(402, "not_paid")
        db.add(VmTopup(user_id=user.id, session_id=sid, chars=qty * _topup_pack()))
        db.commit()
        _mail("topup", user.id, key=sid[-12:], chars=qty * _topup_pack(), price=os.getenv("VM_TOPUP_PRICE", "") if qty == 1 else "")
    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        print(f"[voice-model] topup claim: {e}")
        if not db.query(VmTopup).filter(VmTopup.session_id == sid).first():
            _err(502, "stripe_unavailable")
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
        _mail_sub(user, _save_sub(db, user, s))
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
        _mail_sub(user, _save_sub(db, user, best))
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
    fromCtx: Optional[str] = ""


@router.post("/generate")
def generate(b: GenIn, request: Request, user=Depends(get_current_user), db: Session = Depends(get_db)):
    text = _clean(b.sentence)
    ctx, vc = _opts(b.context, b.voice)
    row = _refresh(db, db.query(VmSub).filter(VmSub.user_id == user.id).first())
    if not _active(row):
        _err(402, "no_subscription")
    if not _rate_ok(f"user:{user.id}"):
        _err(429, "rate_limited")
    h = _hash(f"{text}|{ctx}")          # a different context is new audio, so it counts again; switching the voice for the same sentence is free
    today = _today()
    seen = lambda hh: db.query(VmGen).filter(VmGen.kind == "member", VmGen.user_id == user.id, VmGen.text_hash == hh, VmGen.created_at >= today).first()
    repeat = seen(h)
    prev = _opts(b.fromCtx, vc)[0]
    if not repeat and b.fromCtx and prev != ctx:
        repeat = seen(_hash(f"{text}|{prev}"))          # correcting the context of a sentence just heard is free
    used = _used_today(db, user)
    daily_left = max(0, CONFIG["dailyChars"] - used)
    bal = _topup_balance(db, user)
    if not repeat and len(text) > daily_left + bal:
        _err(403, "daily_limit")
    counted = 0 if repeat else min(len(text), daily_left)       # the daily allowance is spent first,
    from_topup = 0 if repeat else len(text) - counted           # then bought characters
    req, audio, info = _run(b, text, ctx, vc, check=not repeat)
    grow = _gen_row(info, kind="member", user_id=user.id, ip=_ip(request), text_hash=h, chars=len(text), counted_chars=counted)
    db.add(grow)
    db.commit()
    if _first_gen(db, user):
        _mail("welcome", user.id, sentence=text)
    if from_topup:
        db.add(VmTopupUse(gen_id=grow.id, user_id=user.id, chars=from_topup))
        db.commit()
    _remember_voice(db, user, vc)
    extra = {"usedToday": used + counted, "dailyLimit": CONFIG["dailyChars"], "topupLeft": bal - from_topup}
    if req:
        return _stream_payload(req, grow.id, info, **extra)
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
                db.query(VmTopupUse).filter(VmTopupUse.gen_id == req["g"]).delete()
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


_PLAN_KEYS = ("context", "intention", "emotion", "voice", "tempo", "intensity", "pitch_variation", "pitch_movement", "stress", "pauses", "ending", "tags", "text_ok", "performance")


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
    audio, cached, credits = _tts(shaped, vid, model, settings)
    return audio, round((time.time() - t0) * 1000), cached, shaped, settings, vid, credits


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
            audio, ms, cached, shaped, settings, _v, _cr = _speak(text, interp, voice_id=vid)
            return f'<div class="r"><b>{_html.escape(name)}</b> <small>({gender}) {_html.escape(desc)} · {vid} · {ms} ms{" (cached)" if cached else ""}</small><br>{_player(audio)}</div>'
        except Exception as e:
            return f'<div class="r"><b>{_html.escape(name)}</b> <small>{vid}</small><br><em>failed: {_html.escape(str(e)[:160])}</em></div>'

    with ThreadPoolExecutor(max_workers=5) as ex:
        rows = list(ex.map(one, items))
    shaped, settings = _shape(text, interp, _model())
    plan = {k: interp.get(k) for k in _PLAN_KEYS}
    return HTMLResponse(f"""<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">{_PAGE_CSS}
<h2>Voice comparison</h2><p><b>{_html.escape(text)}</b><br><small>model: {_html.escape(_model())}</small></p>
<code>text sent: {_html.escape(shaped)}\nsettings: {_html.escape(json.dumps(settings))}\nplan: {_html.escape(json.dumps(plan, ensure_ascii=False))}</code>{''.join(rows)}""")


@router.get("/benchmarks", response_class=HTMLResponse)
def benchmarks(secret: str = "", voice: str = "both", models: str = "", ctxvoice: str = ""):
    """/voice-model/benchmarks?secret=<CRON_SECRET>   (both female and male; add &voice=male or &voice=female for one)
    The two reference sentences on the standard model (v2), Eleven v4 and v4 turbo (or &models=a,b), with the plan, the exact text and settings sent to
    ElevenLabs, the time each stage took, and the audio. Use it to compare the models and to send samples."""
    _need_secret(secret)
    vcs = [voice] if voice in ("female", "male") else ["female", "male"]
    mlist = [m.strip() for m in (models or "eleven_multilingual_v2,eleven_v4,eleven_v4_turbo").split(",") if m.strip()]
    blocks = []
    for b, vc in [(b, v) for v in vcs for b in BENCHMARKS]:
        t0 = time.time()
        interp, tokens = _interpret(b["text"], b["context"], vc)
        a_ms = round((time.time() - t0) * 1000)
        plan = {k: interp.get(k) for k in _PLAN_KEYS}
        blocks.append(f'<h2>{_html.escape(CONTEXTS[b["context"]]["label"])} · {vc} voice</h2><p><b>{_html.escape(b["text"])}</b><br><small>reference: {_html.escape(b["reference"])} · {_html.escape(b["brief"])}</small></p>'
                      f'<code>analysis: {a_ms} ms{" (cached)" if not tokens else f", {tokens} tokens"}\nplan: {_html.escape(json.dumps(plan, ensure_ascii=False))}</code>')
        for m in mlist:
            try:
                audio, ms, cached, shaped, settings, vid, credits = _speak(b["text"], interp, model=m)
                req = {"voice_id": vid, "model_id": m, "text": shaped, "voice_settings": settings}
                blocks.append(f'<div class="r"><b>{_html.escape(m)}</b> · {_html.escape(VOICES[interp["voice"]]["name"])} · speech generation {ms} ms{" (cached)" if cached else f" · {credits:.0f} credits for {len(shaped)} characters"}<br>{_player(audio)}<code>{_html.escape(json.dumps(req, indent=1, ensure_ascii=False))}</code></div>')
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
    plan = {k: interp.get(k) for k in _PLAN_KEYS}
    same = "<p><b>The intelligence decided no change to the text was needed, so A and B are the same request.</b></p>" if shaped == text else ""
    return HTMLResponse(f"""<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">{_PAGE_CSS}
<h2>Sample A and Sample B</h2><p>Voice: <b>{_html.escape(VOICES[interp['voice']]['name'])}</b> ({_html.escape(vid)}) · model: <b>{_html.escape(model)}</b></p>{same}{''.join(boxes)}
<h3>Delivery plan from the intelligence</h3><code>{_html.escape(json.dumps(plan, indent=1, ensure_ascii=False))}</code>""")


_LAB_DEFAULT = """I was hoping to see you again tonight.
I have an idea to get us back on track.
You look absolutely beautiful tonight.
Would you like to have dinner with me?
I have been thinking about you all day.
Let's walk through the numbers before we decide.
We need to move quickly on this.
I understand your position, and I have a counter proposal.
That number does not work for us.
I led a project that cut our costs by twenty percent.
I am excited about the chance to join your team.
Thank you so much for helping me today.
Today I will present our new strategy.
Our results speak for themselves.
Together, we can change the future.
I enjoy reading because it helps me relax.
In my opinion, technology has changed how we learn.
It is so good to see you!
Do you want to grab a coffee later?
I just wanted to hear your voice."""


def _vhtml(data, text):
    """Pitch verification of a generated recording (pitch_check.py): final tone, pauses, rate."""
    try:
        import pitch_check
        r = pitch_check.analyze(data, text)
        colour = {"FALLING": "#0a7a3c", "RISING": "#a3372d"}.get(r["final_tone"], "#8a6d00")
        return f'<small style="display:block"><b style="color:{colour}">final tone {r["final_tone"]} ({r["final_change_st"]:+.1f} st)</b> · {_html.escape(pitch_check.summary(r).split("| ", 1)[1])}</small>'
    except Exception as e:
        return f'<small style="display:block"><em>pitch check unavailable: {_html.escape(str(e)[:120])}</em></small>'


_MATRIX = [("current settings", None, {}), ("stability 0.0 (creative)", None, {"stability": 0.0}), ("stability 0.5 (natural)", None, {"stability": 0.5}),
           ("falling cue [calmly]", None, {"fall_tag": "[calmly]"}), ("no capitals on the last word", None, {"no_final_caps": True}),
           ("model eleven_v3", "eleven_v3", {}), ("model eleven_multilingual_v2", "eleven_multilingual_v2", {})]


def _matrix_block(text, c, vcs, default_model):
    """One sentence x voices x settings variants: the same plan, the exact instruction, the settings, the audio and the pitch verdict."""
    rows = []
    for vc in vcs:
        try:
            interp, _t = _interpret(text, c, vc)
        except Exception as e:
            rows.append(f"<em>analysis failed: {_html.escape(str(e)[:160])}</em>")
            continue
        for label, mdl, cal in _MATRIX:
            m = mdl or default_model
            if mdl and mdl == default_model:
                continue
            it = dict(interp, _cal=cal)
            shaped, settings = _shape(text, it, m)
            try:
                data, cached, credits = _tts(shaped, _voice_id(it["voice"]), m, settings)
                aud = _player(data) + _vhtml(data, text) + f'<small>{"cached" if cached else f"{credits:.0f} credits"}</small>'
            except Exception as e:
                aud = f"<em>speech failed: {_html.escape(str(e)[:160])}</em>"
            rows.append(f'<div class="r"><b>{vc.upper()} · {_html.escape(VOICES[it["voice"]]["name"])} · {_html.escape(label)}</b><code>{_html.escape(shaped)}\nmodel {_html.escape(m)} · settings {_html.escape(json.dumps(settings))}</code>{aud}</div>')
    return f'<h2>{_html.escape(text)}</h2>' + "".join(rows)


@router.get("/lab", response_class=HTMLResponse)
def lab(secret: str = "", sentences: str = "", ctx: str = "auto", voice: str = "female", model: str = "", audio: int = 1, matrix: int = 0, verify: int = 1):
    """/voice-model/lab?secret=<CRON_SECRET>   The test bench. For every sentence (one per line, up to 40) it shows the AI analysis, the EXACT instruction
    that is sent to ElevenLabs, the settings, the time of each stage, and the audio. &audio=0 shows the analysis and the instruction only (no ElevenLabs cost).
    &voice=male|female   &ctx=auto|romantic|business|...   &model=eleven_v4 (default: the model in .env)."""
    _need_secret(secret)
    both = voice == "both"
    vc = voice if voice in ("female", "male") else "female"
    c = ctx if ctx in CONTEXTS else "auto"
    mdl = model.strip() or _model()
    lines = [" ".join(x.split())[:CONFIG["maxChars"]] for x in (sentences or _LAB_DEFAULT).replace("|", "\n").splitlines()]
    lines = [x for x in lines if x][:40]

    def pair(text):
        """Same plan, both voices: shows whether the instruction and the settings sent to ElevenLabs are identical, and what differs."""
        try:
            fi, tokens = _interpret(text, c, "female")
            mi, _t = _interpret(text, c, "male")
        except Exception as e:
            return f'<div class="r"><b>{_html.escape(text)}</b><br><em>analysis failed: {_html.escape(str(e)[:160])}</em></div>'
        fs, fset = _shape(text, fi, mdl)
        ms_, mset = _shape(text, mi, mdl)
        same_plan = all(fi.get(k) == mi.get(k) for k in ("context", "tags", "stress", "pauses", "ending", "tempo", "intensity", "pitch_variation"))
        verdict = ("<b style='color:#0a7a3c'>SAME instruction text and SAME plan for both voices</b>" if fs == ms_ and same_plan else
                   "<b style='color:#a3372d'>DIFFERENT instruction or plan between the voices</b>")
        sdiff = "identical settings" if fset == mset else f"settings differ (voice calibration): female {json.dumps(fset)} / male {json.dumps(mset)}"
        out = f'<div class="r"><b>{_html.escape(text)}</b><br><small>{_html.escape(CONTEXTS[fi["context"]]["label"])} · {_html.escape(str(fi.get("emotion")))}</small><br>{verdict} · {_html.escape(sdiff)}'
        for name, inter, sh, st in (("female", fi, fs, fset), ("male", mi, ms_, mset)):
            out += f'<code>{name.upper()} · {_html.escape(VOICES[inter["voice"]]["name"])} · {_html.escape(mdl)}\n{_html.escape(sh)}\nsettings: {_html.escape(json.dumps(st))}</code>'
            if audio:
                try:
                    data, ms, cached, _s, _st, _vid, credits = _speak(text, inter, model=mdl)
                    out += f'{_player(data)}{_vhtml(data, text) if verify else ""}<small>{name}: {ms} ms{" (cached)" if cached else f" · {credits:.0f} credits"}</small>'
                except Exception as e:
                    out += f"<em>{name} speech failed: {_html.escape(str(e)[:200])}</em>"
        return out + "</div>"

    def one(text):
        if both:
            return pair(text)
        t0 = time.time()
        try:
            interp, tokens = _interpret(text, c, vc)
        except Exception as e:
            return f'<div class="r"><b>{_html.escape(text)}</b><br><em>analysis failed: {_html.escape(str(e)[:160])}</em></div>'
        a_ms = round((time.time() - t0) * 1000)
        shaped, settings = _shape(text, interp, mdl)
        head = f'<b>{_html.escape(text)}</b><br><small>{_html.escape(CONTEXTS[interp["context"]]["label"])} · {_html.escape(str(interp.get("intention")))} · {_html.escape(str(interp.get("emotion")))} · {_html.escape(VOICES[interp["voice"]]["name"])} · analysis {a_ms} ms{"" if tokens else " (cached)"}</small>'
        plan = {k: interp.get(k) for k in _PLAN_KEYS}
        words = text.split(" ")
        plan["stress_words"] = [words[i] for i in interp.get("stress", [])]
        plan["pause_after"] = [words[q["after_word"]] for q in interp.get("pauses", [])]
        body = f'<code>EXACT INSTRUCTION SENT TO ELEVENLABS ({_html.escape(mdl)}):\n{_html.escape(shaped)}\n\nsettings: {_html.escape(json.dumps(settings))}\nanalysis: {_html.escape(json.dumps(plan, ensure_ascii=False))}</code>'
        play = ""
        if audio:
            try:
                data, ms, cached, _s, _st, _vid, credits = _speak(text, interp, model=mdl)
                play = f'{_player(data)}{_vhtml(data, text) if verify else ""}<small>speech generation {ms} ms{" (cached)" if cached else f" · {credits:.0f} credits"}</small>'
            except Exception as e:
                play = f"<em>speech failed: {_html.escape(str(e)[:200])}</em>"
        return f'<div class="r">{head}{body}{play}</div>'

    if matrix:
        vcs = ["female", "male"] if both else [vc]
        rows = [_matrix_block(x, c, vcs, mdl) for x in lines[:3]]          # cost control: at most 3 sentences per matrix run
    else:
        with ThreadPoolExecutor(max_workers=4) as ex:
            rows = list(ex.map(one, lines))
    form = (f'<form method="get"><input type="hidden" name="secret" value="{_html.escape(secret)}"><textarea name="sentences" rows="6" style="width:100%" placeholder="one sentence per line">'
            f'{_html.escape(chr(10).join(lines))}</textarea><p>voice <select name="voice"><option>female</option><option{" selected" if vc == "male" and not both else ""}>male</option><option{" selected" if both else ""}>both</option></select> '
            f'context <input name="ctx" value="{_html.escape(ctx)}" size="12"> model <input name="model" value="{_html.escape(mdl)}" size="18"> '
            f'<input type="hidden" name="audio" value="0"><label><input type="checkbox" name="audio" value="1"{" checked" if audio else ""}> audio</label> <label><input type="checkbox" name="matrix" value="1"{" checked" if matrix else ""}> matrix (variants, max 3 sentences, costs credits)</label> <button>Run</button></p></form>')
    return HTMLResponse(f'<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">{_PAGE_CSS}<h1>SAIT test bench</h1>{form}{"".join(rows)}')
