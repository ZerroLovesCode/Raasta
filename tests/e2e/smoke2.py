"""Run: uv run --env-file .env python tests/e2e/smoke2.py  (needs Vertex; about 2 minutes)

Step 2 end-to-end through the real endpoints and bridge, with fake browsers:
1. rider asks for a call -> customer session greets with the AI disclosure + 2-key menu;
2. the customer SPEAKS Malayalam (Gemini TTS audio, streamed as mic audio) for two turns -> the agent keeps to
   Malayalam -> note saved -> one-line Hindi relay to the rider;
3. customer hangs up right after the greeting -> rider is told;
4. key 2 -> the agent continues in Hindi;
5. returning customer (#4852, Priya, same address): no menu; the agent opens in Malayalam, reads back the saved
   directions and asks what changed; "nothing changed" -> the note is saved again without asking for directions.
"""
import asyncio, json, re, sys, tempfile
from array import array
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from google import genai
from google.genai import types
import app, tools

TTS = genai.Client(location="us-central1")  # test-only: the TTS model isn't served in asia-south1

tools.DB = Path(tempfile.mkdtemp()) / "db.json"  # never touch the real demo data
MALAYALAM, DEVANAGARI = re.compile(r"[ഀ-ൿ]"), re.compile(r"[ऀ-ॿ]")
SAYS = ["ഹലോ, ഞാൻ വീട്ടിലുണ്ട്.",  # "Hello, I'm at home."
        "ഇല്ല, ഒന്നും മാറിയിട്ടില്ല. ഞാൻ വീട്ടിലുണ്ട്.",  # "No, nothing has changed. I'm at home."
        "ഗേറ്റ് നമ്പർ രണ്ട്, നീല കെട്ടിടം, മൂന്നാം നില. ഞാൻ ഫോൺ എടുത്തില്ലെങ്കിൽ സെക്യൂരിറ്റിയുടെ കയ്യിൽ കൊടുത്തോളൂ."]
# "Gate number two, blue building, third floor. If I don't pick up, give it to security."


def tts_16k(text):
    """Malayalam speech from Gemini TTS (24 kHz PCM), resampled to the 16 kHz the bridge expects."""
    r = TTS.models.generate_content(model="gemini-2.5-flash-tts", contents=text, config=types.GenerateContentConfig(
        response_modalities=["AUDIO"], speech_config=types.SpeechConfig(
            voice_config=types.VoiceConfig(prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name="Kore")))))
    src = array("h"); src.frombytes(r.candidates[0].content.parts[0].inline_data.data)
    out = array("h")
    for i in range(len(src) * 2 // 3):  # linear interpolation, 24k -> 16k
        t = i * 1.5; j = int(t); f = t - j
        out.append(int(src[j] * (1 - f) + src[min(j + 1, len(src) - 1)] * f))
    return out.tobytes()


class FakeWS:
    def __init__(self, name):
        self.name, self.inbox, self.turns, self.buf, self.heard, self.audio = name, asyncio.Queue(), asyncio.Queue(), "", "", 0
    async def accept(self): pass
    async def close(self): pass
    async def receive(self): return await self.inbox.get()
    async def send_bytes(self, b): self.audio += len(b)
    async def send_json(self, ev):
        if ev["type"] == "transcript":
            if ev["role"] == "agent": self.buf += ev["text"]
            else: self.heard += ev["text"]
        if ev["type"] in ("tool", "error"): print(f"  [{self.name}] {ev['type']}: {json.dumps(ev, ensure_ascii=False)[:260]}")
        if ev["type"] == "turn_complete": self.turns.put_nowait(self.buf); self.buf = ""
    async def turn(self, label):
        text = await asyncio.wait_for(self.turns.get(), 40)
        print(f"[{self.name}] {label}: {text!r}")
        return text
    async def talk(self, pcm):
        """Stream speech like the mic worklet does (40 ms chunks, real time), then 1.5 s of silence to end the turn."""
        self.heard = ""
        for i in range(0, len(pcm), 1280):
            self.inbox.put_nowait({"type": "websocket.receive", "bytes": pcm[i:i + 1280]})
            await asyncio.sleep(0.04)
        for _ in range(38):
            self.inbox.put_nowait({"type": "websocket.receive", "bytes": bytes(1280)})
            await asyncio.sleep(0.04)
    def key(self, digit): self.inbox.put_nowait({"type": "websocket.receive", "text": json.dumps({"type": "key", "digit": digit})})
    def hang_up(self): self.inbox.put_nowait({"type": "websocket.disconnect"})


sessions = {}
real_bridge = app.bridge
async def spy(ws, session, **kw):
    sessions[ws.name] = session
    await real_bridge(ws, session, **kw)
app.bridge = spy


def check(label, ok):
    print(f"   {'PASS' if ok else 'FAIL'}: {label}")
    return ok


async def main():
    tools.reset()
    clips = [tts_16k(t) for t in SAYS]
    results = []
    rider = FakeWS("rider")
    ta = asyncio.create_task(app.rider_ws(rider))
    while "rider" not in sessions: await asyncio.sleep(0.1)
    await app.say(sessions["rider"], "Next customer ko call karo, gate pucho")
    await rider.turn("after call request")

    print("--- customer speaks Malayalam")
    phone = FakeWS("customer")
    tb = asyncio.create_task(app.customer_ws(phone))
    greet = await phone.turn("greeting")
    results.append(check("greeting has disclosure + 2-key menu", "AI assistant" in greet and "2 for Hindi" in greet))
    await phone.talk(clips[0])
    reply = await phone.turn("after 'Hello, I'm at home'")
    print(f"   heard: {phone.heard!r}")
    results.append(check("agent switched to Malayalam", bool(MALAYALAM.search(reply))))
    await phone.talk(clips[2])
    bye = await phone.turn("after directions")
    print(f"   heard: {phone.heard!r}")
    results.append(check("agent still in Malayalam", bool(MALAYALAM.search(bye))))
    results.append(check("note saved with language ml", tools.find_order("4821").get("customer_language") == "ml"))
    print("   note:", tools.db["addresses"]["A"]["note"])
    await rider.turn("relay to rider")
    phone.hang_up(); await tb

    print("--- customer hangs up right after the greeting")
    tools.call_customer("4835")
    phone = FakeWS("customer")
    tb = asyncio.create_task(app.customer_ws(phone))
    await phone.turn("greeting")
    phone.hang_up(); await tb
    await rider.turn("after early hang-up")

    print("--- key 2")
    tools.call_customer("4835")
    phone = FakeWS("customer")
    tb = asyncio.create_task(app.customer_ws(phone))
    await phone.turn("greeting")
    phone.key("2")
    hindi = await phone.turn("after key 2")
    results.append(check("key 2 -> Hindi", bool(DEVANAGARI.search(hindi)) or "aap" in hindi.lower()))
    phone.hang_up(); await tb
    await rider.turn("after hang-up")

    print("--- returning customer: #4852, Priya, same address")
    tools.mark_delivered("4821"); tools.call_customer("4852")
    phone = FakeWS("customer")
    tb = asyncio.create_task(app.customer_ws(phone))
    greet = await phone.turn("greeting")
    results.append(check("no language menu", "Press 1" not in greet))
    # The greeting's transcript is sometimes empty or romanised while the audio is fine, so check the audio was
    # spoken and the text, when there is any, isn't the English template.
    results.append(check("greeting spoken, not in English", phone.audio > 0 and "this is Raasta" not in greet))
    await phone.talk(clips[1])
    bye = await phone.turn("after 'nothing changed'")
    print(f"   heard: {phone.heard!r}")
    results.append(check("note saved again for #4852", tools.call.get("status") == "note_saved"
                         and tools.find_order("4852")["note"] is not None))
    print("   note:", tools.db["addresses"]["A"]["note"])
    await rider.turn("relay to rider")
    phone.hang_up(); await tb

    rider.hang_up(); await ta
    print("ALL PASS" if all(results) else "SOME CHECKS FAILED")

asyncio.run(main())
