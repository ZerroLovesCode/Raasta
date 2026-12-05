"""Run: uv run --env-file .env python tests/e2e/smoke34.py  (needs Vertex; about 1 minute)

Steps 3+4 end-to-end on Vertex: #4835 (other address, COD): Decline + no answer -> WhatsApp -> retry -> rules ->
approval (COD filtered) -> supervisor approves reattempt -> failed attempt logged; then #4852 (Priya again, address A)
opens with the saved note. Real handlers, fake rider browser."""
import asyncio, json, sys, tempfile, time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import app, tools

tools.DB = Path(tempfile.mkdtemp()) / "db.json"  # never touch the real demo data

app.RING_S, app.RETRY_S = 3, 2
T0 = time.perf_counter()


class FakeWS:
    def __init__(self):
        self.inbox, self.buf, self.tools, self.heard = asyncio.Queue(), "", [], []
    async def accept(self): pass
    async def close(self): pass
    async def receive(self): return await self.inbox.get()
    async def send_bytes(self, b): pass
    async def send_json(self, ev):
        t = f"{time.perf_counter() - T0:5.1f}s"
        if ev["type"] == "transcript" and ev["role"] == "agent": self.buf += ev["text"]
        if ev["type"] == "tool":
            self.tools.append(ev["name"])
            print(f"{t} tool {ev['name']}({json.dumps(ev['args'], ensure_ascii=False)}) -> {json.dumps(ev['result'], ensure_ascii=False)[:160]}")
        if ev["type"] == "turn_complete" and self.buf:
            print(f"{t} RIDER HEARS: {self.buf!r}"); self.heard.append(self.buf); self.buf = ""


async def until(cond, what, timeout=40):
    end = time.perf_counter() + timeout
    while not cond():
        if time.perf_counter() > end: raise TimeoutError(what)
        await asyncio.sleep(0.2)


sessions = {}
real_bridge = app.bridge
async def spy(ws, session, **kw):
    sessions["rider"] = session
    await real_bridge(ws, session, **kw)
app.bridge = spy


async def main():
    tools.reset()
    tools.call_customer(); tools.save_delivery_note("4821", "kn", True, "Gate 2", "blue building", "3rd floor", "leave with security"); tools.call.clear()
    ws = FakeWS()
    task = asyncio.create_task(app.rider_ws(ws))
    await until(lambda: "rider" in sessions, "rider session")
    A = sessions["rider"]

    print("--- step 3: delivered, next order is #4835 at another address (no note)")
    await app.say(A, "4821 deliver ho gaya.")
    await until(lambda: tools.find_order("4821")["status"] == "delivered", "mark_delivered")
    await asyncio.sleep(3)
    await app.say(A, "Agla order kya hai?")
    await until(lambda: ws.tools.count("get_order") >= 1, "get_order")
    await asyncio.sleep(5)

    print("--- step 4: call, Decline, no answer on retry")
    await app.say(A, "Customer ko call karo.")
    await until(lambda: tools.call.get("status") == "ringing", "ringing")
    await asyncio.sleep(1); print(f"{time.perf_counter()-T0:5.1f}s customer taps Decline:", app.decline())
    await until(lambda: tools.call.get("status") == "unreachable", "unreachable", 30)
    print("   whatsapp:", tools.db["messages"][-1]["text"])
    await until(lambda: tools.db["approvals"], "request_approval", 40)
    ap = tools.db["approvals"][-1]; print("   approval options:", ap["options"])
    await asyncio.sleep(5)

    print("--- supervisor approves reattempt on /ops")
    print("   approve:", await app.approve({"approval_id": ap["id"], "option": "reattempt"}))
    await until(lambda: tools.db["attempts"], "log_failed_attempt")
    await asyncio.sleep(5)
    print("   attempts:", tools.db["attempts"], "| 4835 status:", tools.find_order("4835")["status"])
    print("--- next order #4852: Priya at the same address, saved note first")
    n = len(ws.heard)
    await app.say(A, "Agla order kya hai?")
    await until(lambda: len(ws.heard) > n, "reply about #4852")
    reply = ws.heard[-1]
    ok = "4852" in json.dumps(tools.get_order()) and any(w in reply for w in ("Gate 2", "गेट 2", "गेट दो", "Gate two"))
    print("   PASS: saved note read first" if ok else f"   FAIL: expected the saved note, got {reply!r}")
    print("   rider tool order:", ws.tools)
    ws.inbox.put_nowait({"type": "websocket.disconnect"}); await task
    tools.reset()

asyncio.run(main())
