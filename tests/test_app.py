"""Server logic without Gemini: the rider is offline in these tests, so tell_rider does nothing."""
import asyncio
import os

import pytest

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
    tools.save_delivery_note("kn", True, gate="Gate 2")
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
