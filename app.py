"""Raasta server: relays browser audio to Gemini Live sessions and runs their tool calls."""
import asyncio
import json
import logging
import os

from fastapi import FastAPI, WebSocket
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from google import genai
from google.genai import types

import prompts
import tools

log = logging.getLogger("uvicorn.error")
MODEL = os.environ.get("LIVE_MODEL", "gemini-3.8-live")
client = genai.Client()  # Vertex AI via ADC: reads GOOGLE_GENAI_USE_VERTEXAI / _CLOUD_PROJECT / _CLOUD_LOCATION

app = FastAPI()
app.mount("/static", StaticFiles(directory="static"), name="static")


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


async def bridge(ws: WebSocket, session):
    """Pump audio both ways between one browser and one Live session until either side closes."""

    async def browser_to_gemini():
        while True:
            msg = await ws.receive()
            if msg["type"] == "websocket.disconnect":
                return
            if msg.get("bytes"):
                await session.send_realtime_input(
                    audio=types.Blob(data=msg["bytes"], mime_type="audio/pcm;rate=16000"))
            elif msg.get("text"):
                event = json.loads(msg["text"])
                if event.get("type") == "latency":
                    log.info("turn latency %s ms", event.get("ms"))

    async def gemini_to_browser():
        while True:  # receive() ends after each turn_complete, so keep re-entering it
            async for resp in session.receive():
                if resp.tool_call:
                    replies = []
                    for fc in resp.tool_call.function_calls:
                        result = tools.run(fc.name, fc.args)
                        await ws.send_json({"type": "tool", "name": fc.name, "args": fc.args, "result": result})
                        replies.append(types.FunctionResponse(id=fc.id, name=fc.name, response=result))
                    await session.send_tool_response(function_responses=replies)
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
    done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    for t in pending:
        t.cancel()
    for t in done:
        if t.exception():
            raise t.exception()


@app.websocket("/ws/rider")
async def rider_ws(ws: WebSocket):
    await ws.accept()
    try:
        config = live_config(prompts.RIDER_PROMPT, tools.RIDER_TOOLS, tools.db["rider"]["language"])
        async with client.aio.live.connect(model=MODEL, config=config) as session:
            await ws.send_json({"type": "ready", "model": MODEL})
            await bridge(ws, session)
    except Exception as e:
        log.exception("rider session failed")
        try:
            await ws.send_json({"type": "error", "message": str(e)})
            await ws.close()
        except Exception:
            pass  # browser already gone


@app.get("/rider")
def rider_page():
    return FileResponse("static/rider.html")


@app.get("/api/state")
def state():
    return {**tools.db, "next": tools.get_order()}


@app.post("/api/reset")
def reset():
    tools.reset()
    return state()
