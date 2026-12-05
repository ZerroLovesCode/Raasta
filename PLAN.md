# Raasta prototype plan

## Context
The submission deadline is 6 Dec, two days from now. The project folder holds only CLAUDE.md and the deck PDF, so there is no code to reuse yet. Two deliverables after approval:
1. **`PLAN.md`** in the repo: the architecture and build plan below, copied in close to verbatim.
2. **Step 1 built and running**: the `/rider` page with the Hindi voice loop, the `get_order` tool and per-turn latency.

Your choices: Vertex AI with Application Default Credentials (no API key; project `<project-id>`, `us-central1`); no Gemini Enterprise access, so approvals live on `/ops` and Gemini Enterprise is presented as the production design; the customer side is tested in a second local Chrome tab and runs on a phone via the Cloud Run HTTPS URL once deployed.

## Facts from the current Live API docs (aistudio.google.com/docs/live-api, read 4 Dec 2026)
- **Model:** `gemini-4-live` is AI Studio only. On Vertex `us-central1` we use **`gemini-3.8-live`** (smoke-tested 5 Dec: `hi`, the VAD settings and `BLOCKING` are accepted; Hindi reply after a `get_order` call, about 1.3–1.5 s from a text prompt to the first audio). Fallback: `LIVE_MODEL=gemini-live-2.5-flash-native-audio`, which passes the same test. Leave thinking unset for the lowest latency.
- **Audio in:** raw 16-bit little-endian PCM, mono, sent as `audio/pcm;rate=16000`. **Audio out:** 16-bit PCM at 24 kHz.
- **SDK:** `from google import genai`, then `client.aio.live.connect(model, config)`.
  - Send audio with `send_realtime_input(audio=types.Blob(...))`.
  - Inject text with `send_client_content(turns=..., turn_complete=True)`.
  - Answer tool calls with `send_tool_response(function_responses=[...])`.
- **Barge-in:** the server's voice activity detection (VAD) cancels the reply and sends `server_content.interrupted=True`. The client must stop playback and clear its audio queue.
- **VAD tuning:** `silence_duration_ms` should be 500–800 ms (the default is about 800). `prefix_padding_ms` must stay above 0.
- **Tools:** we declare `behavior: "BLOCKING"` so the agent never talks before the data comes back.
- **Language:** `speech_config.language_code` takes `hi` (confirmed on Vertex); `kn` is still to be checked in step 2. The model can also switch language mid-session when the system prompt allows it.
- **Transcripts:** `input_audio_transcription: {}` and `output_audio_transcription: {}`.
- **Limits:** a session can carry 15 minutes of audio, and a connection lasts about 10 minutes before a GoAway. Demo calls are under 2 minutes, so we skip session resumption.

## Architecture
```
 Rider browser (laptop, Chrome)          Customer browser (2nd tab; phone via Cloud Run)
  mic → worklet 16k PCM ─┐  ┌─ 24k PCM → player       mic → 16k ─┐  ┌─ 24k → player
          JSON events  ◄─┤  │                         events  ◄──┤  │
                   WS /ws/rider                               WS /ws/customer
                         │  │                                     │  │
              ┌──────────▼──┴──────── FastAPI (app.py) ───────────▼──┴──────────┐
              │  RiderBridge ── Live session A (hi, rider tools)                 │
              │        ▲  inject "[CUSTOMER UPDATE] …" (send_client_content)     │
              │        │                                                         │
              │  CustomerBridge ── Live session B (lang chosen on call, tools)   │
              │  tools.py: JSON store (orders, address notes, attempts, approvals)│
              └────────────────────── GET /api/state, POST /api/approve ─────────┘
                                                ▲ polls every 1 s
                                          /ops supervisor page
```
- **One process, one module per concern.** API keys stay on the server, so there are no ephemeral tokens.
- **WebSocket framing.** Binary frames carry PCM audio. Text frames carry JSON events: `transcript`, `tool`, `interrupted`, `turn_complete`, `state`, `ring`.
- **State.** One in-memory dict, written to `data/db.json` on every change and reset from `seed.json` via `POST /api/reset` before each take. Pages poll `/api/state` instead of a pub-sub system (shortcut: noted in code).

### Two-session relay, the core of the demo
1. The rider says "Next customer ko call karo, gate pucho". Session A calls `call_customer(order_id)`.
   - The server marks the call `ringing` and returns `{"status":"ringing"}` to A, which says one Hindi line ("Priya ko call kar raha hoon"). The `/customer` page polls `/api/state` each second and shows Answer.
   - If the phone page is not connected, A gets `{"status":"unreachable"}` instead.
2. The customer taps Answer. The server opens session B with no fixed language code and a system prompt carrying the order context, the questions to ask, and the AI disclosure. It then sends "Call connected, greet now", and B speaks the menu: "Press 1 for English, 2 for Hindi, or just speak in any language you're comfortable with." (changed 5 Dec from a 3-key menu with Kannada on 2).
   - A button press is injected into B as text: "[KEY 2 = Hindi]". Any other language (Kannada, Malayalam, …) is simply spoken, and B continues in it for the whole call.
   - A spoken choice works without extra code because the same session switches language. The chosen language is saved through `save_delivery_note(language=…)`.
3. B collects availability, gate, landmark, floor and handover, then calls `save_delivery_note({...})`. The server:
   - saves the note on the order **and** on the address;
   - pushes the new state;
   - **injects into A**: `[CUSTOMER UPDATE] note=… Tell the rider in ONE short Hindi line.` A speaks the summary, and this is the relay.
4. B thanks the customer and stops talking; the customer taps Hang up. While the call is connected the server ignores the rider's mic, so two local tabs sharing one mic don't talk to each other.
5. Optional, only if time allows: `relay_to_customer(text)` on A, for messages like "tell them 5 minutes", injected into B the same way.

Why injection rather than tool chaining: `send_client_content` with `turn_complete=True` makes A speak immediately, even mid-ride. The server owns the bridge, so neither model has to "wait" on the other.

### Tools
- **Rider session A:**
  - `get_order(order_id?)` returns the next order, payment (COD amount), flags, and the `saved_note` for the address if one exists.
  - `search_fleet_rules(query)` returns the matching rules from `fleet_rules.md`. The file is tiny, so the tool returns the whole file. That is still grounding, and the tool call is visible on screen.
  - `call_customer(order_id)`.
  - `request_approval(order_id, reason)` works out the options in code from the rules (no `leave_with_security` for COD or fragile orders). The model passes no options, so it cannot offer a forbidden one.
  - `mark_delivered(order_id)` (narrowed from `update_status`: "delivered" is the only status the model needs to set).
  - `log_failed_attempt(order_id, reason)`.
- **Customer session B:** `save_delivery_note(language, available, gate, landmark, floor, if_no_answer)`. The field is `if_no_answer`, not `handover`: with `handover` the rider was told to leave the parcel with security even when the customer was home.
- **`send_message` (the WhatsApp mock)** is run by the server in the no-answer path and logged. It is not a model tool, which keeps that path deterministic.

### Audio pipeline
- **Capture.** The browser calls `getUserMedia({audio:{echoCancellation:true, noiseSuppression:true, autoGainControl:true, channelCount:1}})`. Browser noise suppression is our first defence against street noise, as it would be in a real rider app. Earphones are required for the demo so the agent never hears itself and barges in on its own reply.
- **Worklet** (`static/mic-worklet.js`):
  - resamples from the context's native rate to 16 kHz by linear interpolation, because Firefox refuses a 16 kHz context fed by a mic at a different rate;
  - converts float32 to int16;
  - posts 40 ms chunks (640 samples, 1280 bytes) together with the chunk's RMS loudness.
- **Main thread.** Each chunk goes out with `ws.send(chunk)` as binary. The server forwards it with `send_realtime_input(audio=Blob(mime_type="audio/pcm;rate=16000"))`.
- **Return path.** The server forwards each `inline_data` chunk (24 kHz int16) as a binary frame. Playback uses a separate `AudioContext({sampleRate:24000})`: int16 → float32 → AudioBuffer, scheduled gaplessly at `playHead = max(ctx.currentTime, playHead)`. Each source is kept in a list.
- **VAD config:** `silence_duration_ms: 500`, `prefix_padding_ms: 100`, `end_of_speech_sensitivity: HIGH`. These are tuned for a quick end-of-turn and revisited in the noise test (step 5).

### Interruption (barge-in)
- Gemini's server VAD detects speech while the agent is talking and sends `interrupted`. The bridge forwards `{type:"interrupted"}` immediately.
- The player then calls `stop()` on every scheduled source, empties the list, resets `playHead`, and marks the turn on the UI ("✋ interrupted").
- **Stale audio.** No server-side filter is needed. The WebSocket keeps messages in order, so every chunk of the cancelled reply was sent *before* `interrupted`, and flushing the browser queue removes all of it. Dropping audio until the next `turn_complete` was considered and rejected: it could swallow the first chunks of the new reply.
- **Injected text.** Injecting into a speaking session (the relay) interrupts it the same way, through the same path.

### Latency measurement (shown per turn, end of user speech → first reply audio)
- **Measured in the rider's browser**, so it is what the rider actually experiences, network included.
  - The worklet reports RMS per 40 ms chunk. The main thread keeps an adaptive noise floor: a slow-moving minimum of the RMS. A chunk counts as "speech" when its RMS is above 3× the floor, a calibration needed for real street noise.
  - `lastSpeechTs` is the time of the last speech chunk.
  - When the first audio chunk of a new model turn arrives (the first chunk ever, or the first after a `turn_complete` or `interrupted`), `latency = performance.now() − lastSpeechTs`.
  - The page shows the newest value large and the last 10 values in a list, plus the average. Each value is also sent back to the server and stored in `data/metrics.json` for the "measurable value" slide.
- **Honest note.** The figure includes Gemini's 500 ms end-of-speech wait, so "sub-second" means roughly 500 ms VAD plus about 300–500 ms model time. The UI can also show "model ms" (Gemini's last input transcript → first audio, timed on the server) to separate the two.

## Files
```
pyproject.toml            # uv: fastapi, uvicorn[standard], google-genai; dev: pytest
.env.example / .env       # GOOGLE_GENAI_USE_VERTEXAI, GOOGLE_CLOUD_PROJECT, GOOGLE_CLOUD_LOCATION, LIVE_MODEL
.gitignore                # .env, data/, .venv
app.py                    # routes, /ws/rider, /ws/customer, bridge loops, relay, /api/*
tools.py                  # JSON store + tool declarations + implementations + rule filter
prompts.py                # RIDER_PROMPT, CUSTOMER_PROMPT, RETURNING_PROMPT (saved note: no menu, confirm changes)
fleet_rules.md, seed.json # #4821 Priya (prepaid, address A), #4835 Arjun (COD ₹1,240, address B), #4852 Priya again (address A)
static/audio.js           # shared mic + player + latency (used by rider and customer)
static/mic-worklet.js
static/rider.html, customer.html, ops.html
tests/test_tools.py       # store, note reuse, COD rule filter
```
Run with `uv run --env-file .env uvicorn app:app --reload`. uv loads the env file itself, so there is no python-dotenv dependency.

## Build steps (dates are targets)
- **Step 0 (4 Dec, 10 min).**
  - `uv init`, then `uv add fastapi "uvicorn[standard]" google-genai`, then `uv add --dev pytest`.
  - Create `.env`.
  - Smoke test: list the models and confirm the Live model is available (done 5 Dec: `gemini-3.8-live` on Vertex).
- **Step 1 (4–5 Dec): `/rider` Hindi loop, `get_order`, latency.** This is what gets built now.
  - `/ws/rider` bridge:
    - connects to Gemini with `response_modalities=["AUDIO"]`, `speech_config.language_code="hi"`, the VAD settings above, both transcriptions, and the `get_order` declaration (`behavior: BLOCKING`);
    - runs two tasks, browser→Gemini and Gemini→browser;
    - executes tool calls through `tools.run(name, args)` and sends `send_tool_response`;
    - forwards `tool` events so the order card updates.
  - Rider page: a Start button (one tap to start the shift; this is the browser's mic-permission gesture), a status line, the order card, the note card, a transcript, and the latency readout.
  - Test: `tests/test_tools.py` for `get_order` and the store.
- **Step 2 (5 Dec): customer session + relay.**
  - `/customer` page with Answer, the 1/2/3 buttons and Hang up. Decline and bridge ms moved to later (Decline in step 4).
  - Session B and its tools.
  - Injection into A.
  - Built 5 Dec, verified end to end on Vertex with text in place of speech: disclosure + menu read word for word, Kannada after key 2, note saved, one-line Hindi relay.
- **Step 3 (5 Dec): note save + reuse.**
  - `save_delivery_note` writes to the order and the address. `get_order` returns `saved_note`.
  - The rider prompt says: if `saved_note` exists, say it in one line first.
  - `search_fleet_rules` + `fleet_rules.md`.
  - Built 5 Dec. Verified on Vertex: after `mark_delivered(4821)`, the reply for #4835 starts with the note ("Gate 2, blue building, 3rd floor. Priya ka COD order, 1240 rupaye…"). The prompt needed an explicit "START with the note" example; without it the note came last.
- **Step 4 (5–6 Dec): the no-answer path.**
  - Decline, or no answer within 15 s, starts the server path:
    1. mock WhatsApp logged;
    2. one retry after 10 s (2 min in production);
    3. A is told "unreachable" and calls `search_fleet_rules`, then `request_approval`. Options are filtered, so COD gets no "leave with security".
  - `/ops` shows the approval card. A click on Approve sets `/api/approve` and injects the decision into A. A then calls `log_failed_attempt` (or `mark_delivered` for leave with security) and says one line.
  - Built 5 Dec. Verified on Vertex with 3 s / 2 s timers: Decline, WhatsApp logged, retry, unreachable, rules, approval with options [reattempt, return_to_hub], approve, failed attempt logged; one Hindi line at each stage. The whole path takes 15 + 10 + 15 s with no taps, so in the video the customer taps Decline at both rings (about 10 s in total).
- **Step 5 (6 Dec): polish, noise test, record, submit.**
  - Play street noise from a second speaker and tune the VAD sensitivity and the latency noise floor.
  - Add a "Reset demo" button.
  - Show the latency average and phone touches = 0 on screen.
  - Record the 1–2 minute video following the CLAUDE.md script.
  - Cloud Run (next step; decided 5 Dec): reviewers need a public link, so **no IAP**.
    - A secret token from an env var, required as a query parameter on the page routes, both WebSockets and every `/api` endpoint.
    - `--timeout=3600` (WebSockets are cut at the 5 min default), `--max-instances=1` (call state and the rider session live in one process's memory), `--min-instances=1` (scaling to zero wipes `data/db.json`).
    - A service account with only the Vertex AI User role.

**Cut first if behind:** spoken language choice (keep the buttons), `relay_to_customer`, model ms, metrics file, insights, Cloud Run.

## Running it
1. `cp .env.example .env` and set your GCP project. Credentials come from `gcloud auth application-default login`.
2. `uv run --env-file .env uvicorn app:app --reload`
3. Open http://localhost:8000/rider in Chrome.

`POST /api/reset` restores the seed data.

## Verification for step 1
1. `uv run pytest`: the tool and store tests pass.
2. Run `uv run --env-file .env uvicorn app:app --reload` and open `http://localhost:8000/rider` in Chrome with earphones. Click Start.
3. Say "Agla order kya hai?". You should hear a Hindi reply with order #4821, the address and "prepaid". A `get_order` tool event appears, the order card fills in, and a latency value in ms appears.
4. Interrupt mid-reply with "ruko, sirf address batao". Playback stops at once, "interrupted" is shown, and the new reply answers the new question. No stale audio plays.
5. Ask 5–6 more turns and check that each one gets its own latency value. Note the typical numbers in PLAN.md.

## Risks
- The model name and the SDK fields (`behavior`, the sensitivity enums) were confirmed on Vertex by the step 0 smoke test (5 Dec). Mic-based turn-taking and barge-in still need a test in a browser.
- On Linux, Chromium's echo cancellation is unreliable with laptop speakers. Use earphones.
