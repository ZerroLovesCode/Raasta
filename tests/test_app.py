"""Server logic without Gemini: the rider is offline in these tests, so tell_rider does nothing."""
import asyncio
import os
from contextlib import asynccontextmanager

import pytest
from google.genai import types

os.environ.setdefault("GOOGLE_API_KEY", "test")  # app builds a Gemini client at import; these tests never call it
import app  # noqa: E402
import tools  # noqa: E402


@pytest.fixture(autouse=True)
def fast_timers(monkeypatch):
    monkeypatch.setattr(app, "RING_S", 1)  # each ring = two 0.5 s checks
    monkeypatch.setattr(app, "RETRY_S", 0)


def watch(during=None):
    """Ring #4835 and run the timer to the end; `during` runs 0.1 s in, like a tap on the phone."""
    async def main():
        tools.call_customer("4835")
        task = asyncio.create_task(app.watch_call())
        if during:
            await asyncio.sleep(0.1)
            during()
        await task
    asyncio.run(main())


def test_two_missed_rings_send_one_whatsapp_then_unreachable():
    watch()
    assert tools.call["status"] == "unreachable" and len(tools.db["messages"]) == 1


def test_decline_counts_as_no_answer():
    watch(during=app.decline)
    assert tools.call["status"] == "unreachable" and len(tools.db["messages"]) == 1


def test_answered_call_stops_the_timer():
    watch(during=lambda: tools.call.update(status="connected"))
    assert tools.call["status"] == "connected" and not tools.db["messages"]


def test_saved_note_reopens_the_rider_mic():
    tools.call_customer("4821")
    tools.call["status"] = "connected"
    tools.save_delivery_note("4821", "kn", True, gate="Gate 2")
    assert tools.call["status"] == "note_saved"  # rider_ws mutes only while "connected"


def test_approval_waits_while_rider_is_offline():
    ap = tools.request_approval("4835", "unreachable")
    assert "error" in asyncio.run(app.approve({"approval_id": ap["approval_id"], "option": "reattempt"}))
    assert tools.db["approvals"][-1]["status"] == "pending"  # nobody could act on it, so it stays open


def test_access_token_guards_pages_api_and_websockets(monkeypatch):
    from fastapi.testclient import TestClient
    from starlette.websockets import WebSocketDisconnect
    monkeypatch.setattr(app, "TOKEN", "s3cret")
    c = TestClient(app.app)
    for path in ("/", "/rider", "/api/state", "/api/state?k=wrong"):
        r = c.get(path)
        assert r.status_code == 403 and "Access link required" in r.text, path
    assert c.post("/api/reset").status_code == 403
    assert c.get("/api/state?k=s3cret").status_code == 200
    assert c.get("/static/audio.js").status_code == 200  # code only, no data
    with pytest.raises(WebSocketDisconnect):
        with c.websocket_connect("/ws/rider?k=wrong") as ws:
            ws.receive_json()


def test_latency_kept_only_when_plausible_and_averaged():
    app.latencies.clear()
    for ms in (700, 900, "999", -5, True, 10**9, None):
        app.record_latency(ms)
    assert app.latencies == [700, 900]
    assert app.state()["latency"] == {"avg": 800, "turns": 2}
    app.reset()
    assert app.state()["latency"] == {"avg": None, "turns": 0}


class Phone:
    """A fake customer browser: feed it messages, and see whether the server closed it."""
    def __init__(self):
        self.inbox, self.closed = asyncio.Queue(), False
    async def accept(self): pass
    async def receive(self): return await self.inbox.get()
    async def send_json(self, ev): pass
    async def send_bytes(self, b): pass
    async def close(self): self.closed = True


@pytest.fixture
def live(monkeypatch):
    """A fake Gemini Live session for the customer: it sends back whatever is put in `replies`."""
    class Live:
        replies = asyncio.Queue()
        async def send_client_content(self, **kw): pass
        async def send_tool_response(self, **kw): pass
        async def receive(self): yield await self.replies.get()
    session = Live()

    @asynccontextmanager
    async def connect(ws, config):
        yield session
    monkeypatch.setattr(app, "live_session", connect)
    return session


def answer(order_id):
    """Ring this order and answer it on a fake phone; returns the phone and the running customer session."""
    tools.call_customer(order_id)
    phone = Phone()
    return phone, asyncio.create_task(app.customer_ws(phone))


def test_customer_session_saves_to_its_own_order_after_a_new_call(live):
    async def main():
        phone, task = answer("4821")
        await asyncio.sleep(0.05)
        tools.call_customer("4835")  # the rider moved on while Priya is still on the line
        live.replies.put_nowait(types.LiveServerMessage(tool_call=types.LiveServerToolCall(function_calls=[
            types.FunctionCall(id="1", name="save_delivery_note", args={"language": "ml", "available": True, "gate": "Gate 3"})])))
        await asyncio.sleep(0.05)
        assert tools.call["status"] == "ringing"  # Priya's note didn't touch Arjun's call
        tools.call["status"] = "connected"  # Arjun answers on another phone
        phone.inbox.put_nowait({"type": "websocket.disconnect"})  # then Priya hangs up
        await task
    asyncio.run(main())
    assert tools.db["addresses"]["A"]["note"]["gate"] == "Gate 3" and tools.db["addresses"]["B"]["note"] is None
    assert tools.call == {"order_id": "4835", "status": "connected"}  # Priya's hang-up didn't end Arjun's call


def test_new_call_hangs_up_the_previous_customer_then_rings(live):
    async def main():
        phone, task = answer("4821")
        await asyncio.sleep(0.05)
        tools.save_delivery_note("4821", "ml", True, gate="Gate 2")  # note saved, Priya never taps Hang up
        await app.after_tool("call_customer", tools.call_customer("4835"))
        await asyncio.wait_for(task, 1)
        app.watcher.cancel()
        return phone
    assert asyncio.run(main()).closed and not app.customer
    assert tools.call == {"order_id": "4835", "status": "ringing"}
