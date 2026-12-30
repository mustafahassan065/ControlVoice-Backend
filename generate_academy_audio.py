import os, sys, time, httpx

KEY = os.environ.get("ELEVENLABS_API_KEY")
VOICE = os.environ.get("ELEVENLABS_VOICE_ID", "EXAVITQu4vr4xnSDxMaL")
OUT = next((a for a in sys.argv[1:] if not a.startswith("-")), "public/audio/academy")
FORCE = "--force" in sys.argv
B = lambda sec: f' <break time="{sec}s" /> '

# flat = the less effective version, guided = the more effective version (pauses/stress done deliberately)
CLIPS = {
 1: ("I thought I'd missed my chance. Then the phone rang.", f"I thought I'd missed my chance.{B(1.2)}Then the phone rang."),
 2: ("You're coming tomorrow. You're coming tomorrow.", f"You're coming tomorrow.{B(1.0)}You're coming tomorrow?"),
 3: ("I wanted the blue one. I wanted the blue one.", f"I wanted the blue one.{B(1.0)}I wanted the BLUE one."),
 4: ("After the rain stopped we went outside and saw a rainbow over the trees.", f"After the rain stopped,{B(0.6)}we went outside,{B(0.6)}and saw a rainbow over the trees."),
 5: ("Hey Maya I'm glad you're here.", f"Hey, Maya!{B(0.5)}I'm glad you're here."),
 6: ("We finally finished it and I can show you how it works.", f"We FINALLY finished it,{B(0.7)}and I can show you how it works."),
 7: ("Yes I'll start with the main point then give an example.", f"{B(0.9)}Yes.{B(0.6)}I'll start with the main point,{B(0.6)}then give an example."),
 8: ("I almost gave up on learning to swim then I tried practicing for ten minutes at a time by the end of the summer I could swim a full length of the pool.",
     f"I almost gave up on learning to swim.{B(0.9)}Then I tried practicing for ten minutes at a time.{B(1.0)}By the end of the summer, I could swim a full length of the pool."),
 9: ("My point is that practice matters, for example I practised every day, so the takeaway is to start small.",
     f"My point is that practice matters.{B(0.8)}For example, I practised every day.{B(0.8)}So the takeaway is to start small."),
 10: ("I understand the assignment but I'm stuck on how to start could we look at one example together.", f"I understand the assignment,{B(0.6)}but I'm stuck on how to start.{B(0.8)}Could we look at one example together?"),
 11: ("I see why you'd want to decide today I'd prefer to wait until tomorrow so we have time to think it through.", f"I see why you'd want to decide today.{B(0.9)}I'd prefer to wait until tomorrow,{B(0.6)}so we have time to think it through."),
 12: ("Could you send me the photos by Friday I'd like to include them in the slideshow.", f"Could you send me the photos by Friday?{B(0.9)}I'd like to include them in the slideshow."),
}

def make(text, path):
    r = httpx.post(f"https://api.elevenlabs.io/v1/text-to-speech/{VOICE}", timeout=90,
        headers={"xi-api-key": KEY, "accept": "audio/mpeg"},
        json={"text": text, "model_id": "eleven_multilingual_v2", "voice_settings": {"stability": 0.5, "similarity_boost": 0.8}})
    r.raise_for_status()
    open(path, "wb").write(r.content)

if not KEY:
    sys.exit("Set ELEVENLABS_API_KEY first.")
os.makedirs(OUT, exist_ok=True)
for n, (flat, guided) in CLIPS.items():
    for kind, text in (("flat", flat), ("guided", guided)):
        path = os.path.join(OUT, f"lesson-{n}-{kind}.mp3")
        if os.path.exists(path) and not FORCE:
            print("skip", path); continue
        make(text, path); print("ok  ", path); time.sleep(0.6)
print("Done: 24 files in", OUT)
