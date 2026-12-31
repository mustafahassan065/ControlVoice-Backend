#!/usr/bin/env python3
"""Run ONCE (on your server) to create the demo recordings that you did not record yourself.
   The five "more effective" recordings of lessons 4 to 8 are Sevil's own files and are already in public/audio/academy.
   This script makes the 11 missing ones with ElevenLabs. After that the page only plays static mp3 files,
   so replays never cost any ElevenLabs credits.

   export ELEVENLABS_API_KEY=...        # or:  set -a; source .env; set +a
   export ELEVENLABS_VOICE_ID=...       # optional (default: a female voice)
   python3 generate_academy_audio.py /var/www/ControlVoice-Frontend/public/audio/academy
   Existing files are skipped (add --force to redo them)."""
import os, sys, time, httpx

KEY = os.environ.get("ELEVENLABS_API_KEY")
VOICE = os.environ.get("ELEVENLABS_VOICE_ID", "EXAVITQu4vr4xnSDxMaL")
OUT = next((a for a in sys.argv[1:] if not a.startswith("-")), "public/audio/academy")
FORCE = "--force" in sys.argv
B = lambda sec: f' <break time="{sec}s" /> '

FLAT = {"stability": 0.95, "similarity_boost": 0.8, "style": 0.0, "speed": 1.12}   # even, a little hurried
GUIDED = {"stability": 0.45, "similarity_boost": 0.8, "style": 0.35}                 # expressive

# (filename, text, voice settings). Lessons 4-8 "guided" are Sevil's own recordings.
CLIPS = [
 ("lesson-1-flat",   "I thought I'd missed my chance. Then the phone rang.", FLAT),
 ("lesson-1-guided", f"I thought I'd missed my chance.{B(1.2)}Then the phone rang.", GUIDED),
 ("lesson-2-flat",   "I believe we have the right solution?", FLAT),                 # rising ending: uncertain
 ("lesson-2-guided", "I believe we have the right solution.", GUIDED),               # falling ending: confident
 ("lesson-3-flat",   "We increased revenue by thirty percent in six months.", FLAT),
 ("lesson-3-guided", f"We increased revenue by{B(0.25)}THIRTY PERCENT{B(0.3)}in six months.", GUIDED),
 ("lesson-4-flat",   "After the rain stopped we went outside and saw a rainbow over the trees.", FLAT),
 ("lesson-5-flat",   "I've been waiting for this moment for so long and I can't believe it's finally happening.", FLAT),
 ("lesson-6-flat",   "We've finally completed the project and I can't wait to show you what we've achieved.", FLAT),
 ("lesson-7-flat",   "Our decision is based on facts and we are prepared to stand by it?", FLAT),
 ("lesson-8-flat",   "Today we are introducing a revolutionary technology that will change the way people communicate.", FLAT),
]

def make(text, path, vs):
    r = httpx.post(f"https://api.elevenlabs.io/v1/text-to-speech/{VOICE}", timeout=90,
        headers={"xi-api-key": KEY, "accept": "audio/mpeg"},
        json={"text": text, "model_id": "eleven_multilingual_v2", "voice_settings": vs})
    r.raise_for_status()
    open(path, "wb").write(r.content)

if not KEY:
    sys.exit("Set ELEVENLABS_API_KEY first.")
os.makedirs(OUT, exist_ok=True)
for name, text, vs in CLIPS:
    path = os.path.join(OUT, name + ".mp3")
    if os.path.exists(path) and not FORCE:
        print("skip", path); continue
    make(text, path, vs); print("ok  ", path); time.sleep(0.6)
print("Done. Folder:", OUT)
