"""Run: uv run --env-file .env python tests/e2e/smoke2.py  (needs Vertex; about 1 minute)

Step 2 end-to-end: rider asks for a call -> customer session greets with disclosure + menu -> key 2 -> Kannada
-> customer answers -> save_delivery_note -> relay -> rider hears a Hindi line. Real endpoints, fake browsers, text for speech."""
import asyncio, json, re, sys, tempfile
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import app, tools

tools.DB = Path(tempfile.mkdtemp()) / "db.json"  # never touch the real demo data

KANNADA = re.compile(r"[ಀ-೿]")


class FakeWS:
    def __init__(self, name):
        self.name, self.inbox, self.turns, self.buf, self.events = name, asyncio.Queue(), asyncio.Queue(), "", []
    async def accept(self): pass
    async def close(self): pass
    async def receive(self): return await self.inbox.get()
    async def send_bytes(self, b): pass
    async def send_json(self, ev):
        self.events.append(ev)
        if ev["type"] == "transcript" and ev["role"] == "agent": self.buf += ev["text"]
        if ev["type"] in ("tool", "error", "order"): print(f"  [{self.name}] {ev['type']}: {json.dumps(ev, ensure_ascii=False)[:300]}")
        if ev["type"] == "turn_complete": self.turns.put_nowait(self.buf); self.buf = ""
    async def turn(self, label):
        text = await asyncio.wait_for(self.turns.get(), 40)
        print(f"[{self.name}] {label}: {text!r}")
        return text
    def hang_up(self): self.inbox.put_nowait({"type": "websocket.disconnect"})


sessions = {}
real_bridge = app.bridge
async def spy(ws, session, **kw):
    sessions[ws.name] = session
    await real_bridge(ws, session, **kw)
app.bridge = spy


async def main():
    tools.reset()
    rider, phone = FakeWS("rider"), FakeWS("customer")
    ta = asyncio.create_task(app.rider_ws(rider))
    while "rider" not in sessions: await asyncio.sleep(0.1)
    await app.say(sessions["rider"], "Next customer ko call karo, gate pucho")
    await rider.turn("after call request")
    assert tools.call.get("status") == "ringing", tools.call

    tb = asyncio.create_task(app.customer_ws(phone))
    greet = await phone.turn("greeting")
    phone.inbox.put_nowait({"type": "websocket.receive", "text": json.dumps({"type": "key", "digit": "2"})})
    q1 = await phone.turn("after key 2")
    print("   kannada script in reply:", bool(KANNADA.search(q1)))
    await app.say(sessions["customer"], "ಹೌದು, ನಾನು ಮನೆಯಲ್ಲೇ ಇದ್ದೇನೆ. ಗೇಟ್ ನಂಬರ್ 2, ನೀಲಿ ಬಿಲ್ಡಿಂಗ್, ಮೂರನೇ ಮಹಡಿ. ನಾನು ಸಿಗದಿದ್ದರೆ ಸೆಕ್ಯುರಿಟಿಗೆ ಕೊಡಿ.")
    bye = await phone.turn("after directions")
    print("   kannada script in reply:", bool(KANNADA.search(bye)))
    relay = await rider.turn("relay to rider")
    print("   saved note on address A:", tools.db["addresses"]["A"]["note"], "| lang:", tools.db["orders"][0]["customer_language"])
    phone.hang_up(); await tb
    print("   call status after hang-up:", tools.call["status"])

    print("--- customer hangs up right after the greeting: rider must still hear something")
    tools.call_customer("4835")
    phone2 = FakeWS("customer")
    tb = asyncio.create_task(app.customer_ws(phone2))
    await phone2.turn("greeting")
    phone2.hang_up(); await tb
    await rider.turn("after early hang-up")
    rider.hang_up(); await ta
    tools.reset()

asyncio.run(main())
