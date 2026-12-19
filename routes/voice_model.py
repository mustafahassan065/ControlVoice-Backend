"""
Voice Control AI: "How should I say this?"  (audio-only speech modelling)         routes/voice_model.py   router prefix: /voice-model

main.py:   from routes import voice_model      app.include_router(voice_model.router)
env:       ELEVENLABS_API_KEY   (text-to-speech)
           OPENAI_API_KEY       (already exists; used for the small sentence-interpretation model + free moderation)
           STRIPE_SECRET_KEY    (restricted key: Checkout Sessions = read, Subscriptions = write, Customers = read)
optional:  ELEVENLABS_MODEL (default eleven_multilingual_v2), VM_USD_PER_CREDIT (default 0.0003 = $0.30 per 1,000 credits, only for the cost log),
           VM_FREE_DAILY_GENS (default 400, max free demos per day for the whole site), VM_CACHE_DIR (default ./vm_cache),
           CRON_SECRET (protects /voice-model/stats)

No Tavus, no avatar, no video, no microphone, no speech recognition. Free: 2 sentences per visitor (browser id + IP), no registration.
Paid (weekly $4.99 / monthly $9.99 via Stripe Payment Links): 1,000 characters per day, unlimited replays (replays never reach the server).
"""
import base64
import hashlib
import json
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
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
    "freeDailyGens": int(os.getenv("VM_FREE_DAILY_GENS", "400")),   # site-wide daily cap for free demos (spending protection)
    "usdPerCredit": float(os.getenv("VM_USD_PER_CREDIT", "0.0003")),   # only for the cost log
    "interpreter": "gpt-4o-mini",
}

# Small library of ElevenLabs premade voices. The interpreter picks one per sentence. Replace the ids freely.
VOICES = {
    "warm_f":   {"id": "EXAVITQu4vr4xnSDxMaL", "desc": "soft, warm, intimate female voice (romantic, gentle, compassionate)"},
    "clear_f":  {"id": "21m00Tcm4TlvDq8ikWAM", "desc": "calm, clear, articulate female voice (professional, measured, reassuring)"},
    "deep_m":   {"id": "pNInz6obpgDQGcFmaJgB", "desc": "deep, steady male voice (authoritative, confident, assertive)"},
    "bright_m": {"id": "TxGEqnHWrfWFTfGW9XjX", "desc": "bright, warm, expressive male voice (joyful, friendly, enthusiastic)"},
}

CACHE_DIR = os.getenv("VM_CACHE_DIR", "vm_cache")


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


for _t in (VmGen.__table__, VmSub.__table__):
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


# ═════════════════════════════════════ INTERPRETATION LAYER (small model) ═════════════════════════════════════
_INTERPRET_PROMPT = """You are the speech-modelling brain of Voice Control AI, built on Sevil Velsha's Voice Control Method
(intonation, stress, pauses, tempo). A user typed ONE English sentence. Decide how a skilled speaker would say it.
Never change, add or remove any word. Return ONLY valid JSON:
{
 "intention": "what the speaker wants to achieve (3-6 words)",
 "emotion": "one or two words",
 "situation": "where it is said (3-6 words)",
 "voice": one of %(voices)s,
 "intensity": number 0.0-1.0 (0 = very calm, 1 = very expressive),
 "tempo": "slow" | "medium" | "fast",
 "pauses": [ {"after_word": index (0-based) of a word in the sentence, "length": "short" | "medium" | "long"} ],
 "tag": a 1-3 word delivery tag in square brackets for an expressive model, e.g. "[softly]" "[warmly]" "[excited]" "[calmly]" "[firmly]" "[gently]"
}
Rules: at most 3 pauses and only at natural phrase boundaries (after a comma, before a key word, or before the final idea).
Choose the voice that best matches the emotion and situation. Examples:
- "I was hoping to see you again tonight." -> warm, soft, romantic, slow, voice warm_f
- "I have an idea to get us back on track." -> confident, authoritative, measured, voice deep_m
- "I'm so happy for you!" -> joyful, expressive, enthusiastic, voice bright_m, high intensity
- "I believe I would be a valuable addition to your team." -> professional, confident, articulate, voice clear_f
- "I was expecting a slightly higher offer." -> calm, assertive, controlled, slow, voice deep_m
- "I'm so sorry to hear that." -> gentle, compassionate, sincere, slow, voice warm_f
Sentence: %(sentence)s"""

_FALLBACK = {"intention": "be understood", "emotion": "confident", "situation": "everyday conversation", "voice": "clear_f",
             "intensity": 0.45, "tempo": "medium", "pauses": [], "tag": "[calmly]"}


def _interpret(text):
    """Returns (interpretation dict, tokens used, cached). Interpretations are cached on disk by sentence."""
    path = os.path.join(CACHE_DIR, "i_" + _hash(text) + ".json")
    try:
        if os.path.exists(path):
            with open(path) as f:
                return json.load(f), 0
    except Exception:
        pass
    key = os.getenv("OPENAI_API_KEY")
    if not key:
        return dict(_FALLBACK), 0
    try:
        body = {"model": CONFIG["interpreter"], "temperature": 0.3, "max_tokens": 300, "response_format": {"type": "json_object"},
                "messages": [{"role": "user", "content": _INTERPRET_PROMPT % {"voices": json.dumps(list(VOICES)), "sentence": json.dumps(text)}}]}
        with httpx.Client(timeout=20) as c:
            r = c.post("https://api.openai.com/v1/chat/completions", headers={"Authorization": f"Bearer {key}"}, json=body)
        if r.status_code >= 300:
            return dict(_FALLBACK), 0
        j = r.json()
        d = json.loads(j["choices"][0]["message"]["content"])
        tokens = int((j.get("usage") or {}).get("total_tokens", 0))
        if d.get("voice") not in VOICES:
            d["voice"] = "clear_f"
        d["intensity"] = max(0.0, min(1.0, float(d.get("intensity", 0.45))))
        if d.get("tempo") not in ("slow", "medium", "fast"):
            d["tempo"] = "medium"
        tag = str(d.get("tag") or "[calmly]")
        d["tag"] = tag if tag.startswith("[") and tag.endswith("]") and len(tag) <= 24 else "[calmly]"
        try:
            os.makedirs(CACHE_DIR, exist_ok=True)
            with open(path, "w") as f:
                json.dump(d, f)
        except Exception:
            pass
        return d, tokens
    except Exception as e:
        print(f"[voice-model] interpret failed: {e}")
        return dict(_FALLBACK), 0


def _shape(text, interp, model):
    """Turns the interpretation into (text for ElevenLabs, voice_settings, speed). The WORDS are never changed:
    only pause markers (and, for eleven_v3, one delivery tag) are added around them."""
    words = text.split(" ")
    pauses = {}
    for p in (interp.get("pauses") or [])[:3]:
        try:
            i, ln = int(p.get("after_word")), p.get("length")
        except Exception:
            continue
        if 0 <= i < len(words) - 1:
            pauses[i] = {"short": 0.3, "medium": 0.6, "long": 0.9}.get(ln, 0.4)
    v3 = model.startswith("eleven_v3")
    out = []
    for i, w in enumerate(words):
        out.append(w)
        if i in pauses:
            out.append("..." if v3 else f'<break time="{pauses[i]:.1f}s" />')
    shaped = " ".join(out)
    if v3:
        shaped = f"{interp.get('tag', '[calmly]')} {shaped}"
    inten = float(interp.get("intensity", 0.45))
    stability = round(0.75 - 0.5 * inten, 2)                 # calm -> steady, expressive -> more variation
    if v3:
        stability = 0.0 if inten > 0.66 else 0.5 if inten > 0.25 else 1.0   # v3 accepts 0.0 / 0.5 / 1.0
    settings = {"stability": stability, "similarity_boost": 0.8, "style": round(0.15 + 0.6 * inten, 2), "use_speaker_boost": True}
    speed = {"slow": 0.9, "medium": 1.0, "fast": 1.08}.get(interp.get("tempo"), 1.0)
    if not v3:
        settings["speed"] = speed
    return shaped, settings


def _synthesize(text, interp):
    key = os.getenv("ELEVENLABS_API_KEY")
    if not key:
        raise RuntimeError("ELEVENLABS_API_KEY missing")
    model = os.getenv("ELEVENLABS_MODEL", "eleven_multilingual_v2")
    voice = VOICES[interp["voice"]]["id"]
    shaped, settings = _shape(text, interp, model)
    cache_key = _hash(json.dumps([text, voice, model, shaped, settings], sort_keys=True))
    path = os.path.join(CACHE_DIR, "a_" + cache_key + ".mp3")
    if os.path.exists(path):
        with open(path, "rb") as f:
            return f.read(), True, 0.0, model
    with httpx.Client(timeout=45) as c:
        r = c.post(f"https://api.elevenlabs.io/v1/text-to-speech/{voice}", params={"output_format": "mp3_44100_128"},
                   headers={"xi-api-key": key, "Content-Type": "application/json", "Accept": "audio/mpeg"},
                   json={"text": shaped, "model_id": model, "voice_settings": settings})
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
    return r.content, False, credits, model


def _produce(text):
    """interpret + synthesize. Returns (mp3, info) where info has the cost fields for the log."""
    interp, tokens = _interpret(text)
    audio, cached, credits, model = _synthesize(text, interp)
    cost = credits * CONFIG["usdPerCredit"] + tokens * 0.0000004   # gpt-4o-mini ≈ $0.15/M in, $0.60/M out
    return audio, {"voice": interp["voice"], "model": model, "cached": cached, "credits": credits, "tokens": tokens,
                   "cost": round(cost, 6), "emotion": interp.get("emotion"), "intention": interp.get("intention")}


def _payload(audio, info, **extra):
    return dict({"audio": base64.b64encode(audio).decode(), "mime": "audio/mpeg", "emotion": info.get("emotion")}, **extra)


# ═══════════════════════════════════════════════ FREE (no login) ════════════════════════════════════════════
class FreeIn(BaseModel):
    sentence: str
    anon: Optional[str] = None


@router.post("/free")
def free(b: FreeIn, request: Request, db: Session = Depends(get_db)):
    text = _clean(b.sentence)
    ip, anon = _ip(request), (b.anon or "")[:64]
    if not _rate_ok("ip:" + ip) or (anon and not _rate_ok("anon:" + anon)):
        _err(429, "rate_limited")
    h = _hash(text)
    q = db.query(VmGen).filter(VmGen.kind == "free")
    mine = q.filter((VmGen.ip == ip) | ((VmGen.anon == anon) if anon else False)).all()
    used = {r.text_hash for r in mine}
    if h not in used and len(used) >= CONFIG["freeSentences"]:
        _err(402, "free_used")
    today = _now().replace(hour=0, minute=0, second=0, microsecond=0)
    if (db.query(func.count(VmGen.id)).filter(VmGen.kind == "free", VmGen.created_at >= today).scalar() or 0) >= CONFIG["freeDailyGens"]:
        _err(503, "busy")
    if h not in used and not _moderated_ok(text):
        _err(400, "not_allowed")
    try:
        audio, info = _produce(text)
    except Exception as e:
        print(f"[voice-model] free failed: {e}")
        _err(502, "unavailable")            # nothing is counted when generation fails
    db.add(VmGen(kind="free", ip=ip, anon=anon, text_hash=h, chars=len(text), counted_chars=0, voice=info["voice"], model=info["model"],
                 cached=info["cached"], credits=info["credits"], llm_tokens=info["tokens"], cost_usd=info["cost"]))
    db.commit()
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
        "maxChars": CONFIG["maxChars"],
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


@router.post("/generate")
def generate(b: GenIn, request: Request, user=Depends(get_current_user), db: Session = Depends(get_db)):
    text = _clean(b.sentence)
    row = _refresh(db, db.query(VmSub).filter(VmSub.user_id == user.id).first())
    if not _active(row):
        _err(402, "no_subscription")
    if not _rate_ok(f"user:{user.id}"):
        _err(429, "rate_limited")
    h = _hash(text)
    today = _now().replace(hour=0, minute=0, second=0, microsecond=0)
    repeat = db.query(VmGen).filter(VmGen.kind == "member", VmGen.user_id == user.id, VmGen.text_hash == h, VmGen.created_at >= today).first()
    used = _used_today(db, user)
    if not repeat and used + len(text) > CONFIG["dailyChars"]:
        _err(403, "daily_limit")
    if not repeat and not _moderated_ok(text):
        _err(400, "not_allowed")
    try:
        audio, info = _produce(text)
    except Exception as e:
        print(f"[voice-model] member failed: {e}")
        _err(502, "unavailable")
    counted = 0 if repeat else len(text)
    db.add(VmGen(kind="member", user_id=user.id, ip=_ip(request), text_hash=h, chars=len(text), counted_chars=counted, voice=info["voice"],
                 model=info["model"], cached=info["cached"], credits=info["credits"], llm_tokens=info["tokens"], cost_usd=info["cost"]))
    db.commit()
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