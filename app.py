"""Raasta server: relays browser audio to Gemini Live sessions and runs their tool calls."""
import asyncio
import json
import logging
import os
import secrets
from contextlib import asynccontextmanager
from urllib.parse import parse_qs

from fastapi import FastAPI, WebSocket
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from google import genai
from google.genai import types

import prompts
import tools

log = logging.getLogger("uvicorn.error")
MODEL = os.environ.get("LIVE_MODEL", "gemini-3.8-live")
client = genai.Client()  # Vertex AI via ADC: reads GOOGLE_GENAI_USE_VERTEXAI / _CLOUD_PROJECT / _CLOUD_LOCATION

# Shared-link access: every page, API call and WebSocket must carry ?k=<ACCESS_TOKEN>. Unset locally = no check;
# on Cloud Run (K_SERVICE is set there) a missing token is a startup error, so the service can never be left open.
TOKEN = os.environ.get("ACCESS_TOKEN", "")
if os.environ.get("K_SERVICE") and not TOKEN:
    raise RuntimeError("ACCESS_TOKEN must be set on Cloud Run")
DENIED = ("<!doctype html><meta name=viewport content='width=device-width'><title>Raasta</title>"
          "<body style='font-family:system-ui;padding:24px'><h1>Access link required</h1>"
          "<p>Open Raasta with the full link you were given (it ends in <code>?k=…</code>).</p>")


class RequireToken:
    """ASGI middleware, so the same check covers HTTP routes and WebSockets. Static JS/CSS is public (no data)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if TOKEN and scope["type"] in ("http", "websocket") and not scope["path"].startswith("/static/"):
            k = parse_qs(scope["query_string"].decode()).get("k", [""])[0]
            if not secrets.compare_digest(k.encode(), TOKEN.encode()):  # constant time: no guessing by timing
                if scope["type"] == "websocket":
                    await receive()  # the websocket.connect message
                    await send({"type": "websocket.close", "code": 1008})  # handshake refused (403)
                else:
                    await HTMLResponse(DENIED, status_code=403)(scope, receive, send)
                return
        await self.app(scope, receive, send)


app = FastAPI()
app.add_middleware(RequireToken)
app.mount("/static", StaticFiles(directory="static"), name="static")

KEYS = {"1": "English", "2": "Hindi"}  # the customer's keypad menu; any other language is just spoken
RING_S, RETRY_S = 15, 10  # no answer after 15 s -> WhatsApp -> retry after 10 s (about 2 min in production)
rider = {}  # the rider's open browser socket + Live session, so customer updates can be relayed into it
customer = {}  # the open customer call's socket + hang-up signal, so a new call can end it first
watcher = None  # the running no-answer timer for the current call
latencies = []  # per-turn ms reported by the browsers, for the ops dashboard. shortcut: in memory, last 200 only


def record_latency(ms):
    """Keep a browser-reported turn latency if it is a plausible number (it comes from the client)."""
    if isinstance(ms, (int, float)) and not isinstance(ms, bool) and 0 < ms < 60000:
        latencies.append(round(ms))
        del latencies[:-200]


def live_config(system_prompt, tool_decls, language=None):
    return types.LiveConnectConfig(
        response_modalities=["AUDIO"],
        system_instruction=system_prompt,
        tools=tool_decls,
        speech_config=types.SpeechConfig(language_code=language) if language else None,
        input_audio_transcription=types.AudioTranscriptionConfig(),
        output_audio_transcription=types.AudioTranscriptionConfig(),
        realtime_input_config=types.RealtimeInputConfig(
            automatic_activity_detection=types.AutomaticActivityDetection(
                # 500 ms of silence ends a turn: the low end of Google's advice, for faster replies.
                silence_duration_ms=500,
                prefix_padding_ms=100,
                end_of_speech_sensitivity=types.EndSensitivity.END_SENSITIVITY_HIGH,
            )
        ),
    )


async def say(session, text):
    """Inject a text turn (a key press, a call event, a customer update); the model answers it right away."""
    await session.send_client_content(turns=types.Content(role="user", parts=[types.Part(text=text)]))


async def tell_rider(text, order=None):
    """Inject a server event into the rider's session (and refresh the order card). No-op if the rider is offline."""
    if not rider:
        return
    try:
        if order:
            await rider["ws"].send_json({"type": "order", "order": order})
        await rider["ws"].send_json({"type": "server_turn"})  # the reply isn't to the rider: don't time it as latency
        await say(rider["session"], text)
    except Exception:
        log.exception("telling the rider failed")  # never let the rider side break the caller (customer call, /ops)


async def relay_to_rider(order_id):
    """Hand the customer's saved note to the rider's session, which speaks it as one Hindi line."""
    order = tools.get_order(order_id)
    await tell_rider(f"[CUSTOMER UPDATE] {order['customer']} answered the call for order #{order['id']}. "
                     f"Note: {json.dumps(order['note'])}. Tell the rider in ONE short Hindi line.", order)


async def watch_call():
    """Fleet rule 4 for a ringing call: no answer (or Decline) -> mock WhatsApp -> one retry -> customer unreachable."""
    order_id = tools.call["order_id"]
    for attempt in (1, 2):
        for _ in range(RING_S * 2):
            if tools.call.get("status") != "ringing":
                break
            await asyncio.sleep(0.5)
        if tools.call.get("order_id") != order_id or tools.call.get("status") not in ("ringing", "declined"):
            return  # answered, or the demo was reset
        if attempt == 1:  # still ringing, or declined
            tools.call["status"] = "waiting"
            tools.send_message(order_id)
            await tell_rider(f"[CALL UPDATE] No answer for order #{order_id}. WhatsApp sent; calling again in "
                             f"{RETRY_S} seconds. Tell the rider in ONE short Hindi line, mentioning the WhatsApp.")
            await asyncio.sleep(RETRY_S)
            if tools.call.get("order_id") != order_id:
                return
            tools.call["status"] = "ringing"
    tools.call["status"] = "unreachable"
    await tell_rider(f"[CALL UPDATE] Customer unreachable for order #{order_id}: no answer after a WhatsApp and one "
                     f"retry. Check the fleet rules, then ask the supervisor.")


async def after_tool(name, result):
    """Server-side follow-ups to a tool call: relay a saved note, or start the no-answer timer for a new call."""
    global watcher
    if "error" in result:
        return
    if name == "save_delivery_note":
        await relay_to_rider(result["order_id"])
    elif name == "call_customer":
        if customer:
            customer["hangup"].set()  # the previous customer is still on the line: end that call first
        if watcher:
            watcher.cancel()  # a new call replaces the old timer
        watcher = asyncio.create_task(watch_call())


async def bridge(ws: WebSocket, session, muted=lambda: False, args=None, stop=None):
    """Pump audio both ways between one browser and one Live session until either side closes (or `stop` is set).
    `args` are added to every tool call, e.g. the customer session's own order id."""

    async def browser_to_gemini():
        while True:
            msg = await ws.receive()
            if msg["type"] == "websocket.disconnect":
                return
            if msg.get("bytes"):
                if not muted():
                    await session.send_realtime_input(
                        audio=types.Blob(data=msg["bytes"], mime_type="audio/pcm;rate=16000"))
            elif msg.get("text"):
                event = json.loads(msg["text"])
                if event.get("type") == "latency":
                    log.info("turn latency %s ms", event.get("ms"))
                    record_latency(event.get("ms"))
                elif event.get("type") == "key" and event.get("digit") in KEYS:
                    await say(session, f"[KEY {event['digit']} = {KEYS[event['digit']]}]")

    async def gemini_to_browser():
        while True:  # receive() ends after each turn_complete, so keep re-entering it
            async for resp in session.receive():
                if resp.tool_call:
                    calls = [(fc, tools.run(fc.name, {**(fc.args or {}), **(args or {})})) for fc in resp.tool_call.function_calls]
                    for fc, result in calls:
                        await ws.send_json({"type": "tool", "name": fc.name, "args": fc.args, "result": result})
                    await session.send_tool_response(function_responses=[
                        types.FunctionResponse(id=fc.id, name=fc.name, response=result) for fc, result in calls])
                    for fc, result in calls:
                        await after_tool(fc.name, result)
                sc = resp.server_content
                if not sc:
                    continue
                # WebSocket order is preserved, so every chunk of a cancelled reply was sent before this flag:
                # the browser only has to flush what it already queued.
                if sc.interrupted:
                    await ws.send_json({"type": "interrupted"})
                if sc.model_turn:
                    for part in sc.model_turn.parts:
                        if part.inline_data and part.inline_data.data:
                            await ws.send_bytes(part.inline_data.data)  # 24 kHz 16-bit PCM
                if sc.input_transcription and sc.input_transcription.text:
                    await ws.send_json({"type": "transcript", "role": "user", "text": sc.input_transcription.text})
                if sc.output_transcription and sc.output_transcription.text:
                    await ws.send_json({"type": "transcript", "role": "agent", "text": sc.output_transcription.text})
                if sc.turn_complete:
                    await ws.send_json({"type": "turn_complete"})

    tasks = [asyncio.create_task(browser_to_gemini()), asyncio.create_task(gemini_to_browser())]
    if stop:
        tasks.append(asyncio.create_task(stop.wait()))
    done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    for t in pending:
        t.cancel()
    for t in done:
        if t.exception():
            raise t.exception()


@asynccontextmanager
async def live_session(ws: WebSocket, config):
    """Open a Live session for this browser. Any failure is logged and shown to the browser, then the socket closes."""
    try:
        async with client.aio.live.connect(model=MODEL, config=config) as session:
            await ws.send_json({"type": "ready", "model": MODEL})
            yield session
    except Exception as e:
        log.exception("live session failed")
        try:
            await ws.send_json({"type": "error", "message": str(e)})
            await ws.close()
        except Exception:
            pass  # browser already gone


@app.websocket("/ws/rider")
async def rider_ws(ws: WebSocket):
    await ws.accept()
    config = live_config(prompts.RIDER_PROMPT, tools.RIDER_TOOLS, tools.db["rider"]["language"])
    try:
        async with live_session(ws, config) as session:
            rider.update(ws=ws, session=session)
            # The copilot stops listening to the rider while the customer is on the line (also stops two local
            # test tabs sharing one mic from talking to each other).
            await bridge(ws, session, muted=lambda: tools.call.get("status") == "connected")
    finally:
        if rider.get("ws") is ws:  # an older tab closing must not disconnect a newer rider
            rider.clear()


@app.websocket("/ws/customer")
async def customer_ws(ws: WebSocket):
    """The customer's phone answering the ringing call: a second Live session with no fixed language."""
    await ws.accept()
    if tools.call.get("status") != "ringing":
        await ws.send_json({"type": "error", "message": "No incoming call"})
        await ws.close()
        return
    order_id = tools.call["order_id"]  # this session belongs to this order, whatever call the rider starts next
    tools.call["status"] = "connected"
    hangup = asyncio.Event()
    customer.update(ws=ws, hangup=hangup)
    config = live_config(prompts.customer_prompt(tools.get_order(order_id)), tools.CUSTOMER_TOOLS)
    try:
        async with live_session(ws, config) as session:
            await say(session, "[CALL CONNECTED]")
            await bridge(ws, session, args={"order_id": order_id}, stop=hangup)
        if hangup.is_set():
            await ws.close()  # a newer call replaced this one: the phone shows "Call ended"
    finally:
        if customer.get("ws") is ws:
            customer.clear()
        if tools.call.get("order_id") == order_id:  # a newer call's state is not ours to touch
            if tools.call.get("status") == "connected":  # still no note: hung up early (or the call failed)
                await tell_rider(f"[CALL UPDATE] The call for order #{order_id} ended without directions. "
                                 f"Tell the rider in ONE short Hindi line.")
            if tools.call.get("status") in ("connected", "note_saved"):
                tools.call["status"] = "ended"


@app.get("/")
def home_page():
    return FileResponse("static/index.html")


@app.get("/rider")
def rider_page():
    return FileResponse("static/rider.html")


@app.get("/customer")
def customer_page():
    return FileResponse("static/customer.html")


@app.get("/ops")
def ops_page():
    return FileResponse("static/ops.html")


@app.get("/demo")
def demo_page():
    return FileResponse("static/demo.html")


@app.post("/api/decline")
def decline():
    if tools.call.get("status") == "ringing":
        tools.call["status"] = "declined"  # watch_call treats it like no answer
    return tools.call


@app.post("/api/approve")
async def approve(body: dict):
    """The supervisor's decision from /ops, injected into the rider's session so it acts and tells the rider."""
    if not rider:  # nobody would act on it: keep the request pending instead
        return {"error": "Rider app is offline. Reconnect the rider, then approve again."}
    result = tools.decide(body.get("approval_id"), body.get("option"))
    if "error" not in result:
        await tell_rider(f"[SUPERVISOR] Decision for order #{result['order_id']}: {result['decision']}.")
    return result


@app.get("/api/state")
def state():
    avg = round(sum(latencies) / len(latencies)) if latencies else None
    return {**tools.db, "next": tools.get_order(), "call": tools.call, "latency": {"avg": avg, "turns": len(latencies)}}


@app.post("/api/reset")
def reset():
    tools.reset()
    latencies.clear()
    return state()
