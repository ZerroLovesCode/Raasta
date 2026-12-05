# Raasta

A hands-free voice copilot for delivery riders, built for the Build with Google Gemini (Voice & Conversational AI)
challenge. Near a drop, the rider says one short Hindi command. Raasta phones the customer in the customer's own
language, collects gate, landmark and floor directions, checks the fleet's rules, and reads back a one-line summary in
Hindi. Saved notes are reused by the next delivery to the same address, and exceptions (for example a cash-on-delivery
customer who doesn't answer) go to a supervisor for approval.

## Architecture

```
 Rider page (/rider)              Customer page (/customer)          Ops page (/ops)
  mic 16 kHz ─┐  ┌─ 24 kHz audio    mic ─┐  ┌─ audio                   polls /api/state,
   WS /ws/rider  │                   WS /ws/customer                   POST /api/approve
              ▼  │                        ▼  │                               │
 ┌──────────── FastAPI (app.py): one process, one asyncio loop ─────────────┴──────┐
 │ Live session A: Hindi, rider tools  ◄── server injects [CUSTOMER UPDATE],        │
 │                                         [CALL UPDATE], [SUPERVISOR] turns        │
 │ Live session B: no fixed language, opens with AI disclosure + 1/2 menu           │
 │ tools.py: JSON store (orders, address notes, approvals, attempts, messages),     │
 │           fleet_rules.md, COD guardrail in code                                  │
 └──────────────────────── Gemini Live API on Vertex AI (gemini-3.8-live) ──────────┘
```

- Two Gemini Live sessions, one per person, each in their own language. The server bridges them: when the customer's
  note is saved, it is injected into the rider's session, which speaks it in Hindi.
- Tools: `get_order`, `call_customer`, `save_delivery_note`, `mark_delivered`, `search_fleet_rules`,
  `request_approval`, `log_failed_attempt`. The no-answer path (mock WhatsApp, one retry) runs on the server.
- Prototype shortcuts: data is a JSON file in one process, telephony and WhatsApp are mocked, and the supervisor uses
  `/ops` (Gemini Enterprise in the production design). See [PLAN.md](PLAN.md) for the full design and decisions.

## Run locally

Needs [uv](https://docs.astral.sh/uv/), Python 3.12, and Google Cloud Application Default Credentials with Vertex AI
enabled (`gcloud auth application-default login`).

```sh
cp .env.example .env               # set GOOGLE_CLOUD_PROJECT
uv run --env-file .env uvicorn app:app --reload
```

Open http://localhost:8000, wear earphones, and follow "How to try it". Without `ACCESS_TOKEN` in `.env`, no access
link is needed locally.

Tests: `uv run pytest` (no cloud needed). End-to-end checks against Vertex, run by hand:
`uv run --env-file .env python tests/e2e/smoke2.py` and `tests/e2e/smoke34.py`.

## Deploy (Cloud Run, asia-south1)

Pages, API calls and WebSockets all require `?k=<ACCESS_TOKEN>`. The service refuses to start on Cloud Run without one.

One-time setup: the APIs, and two service accounts. `raasta-run` runs the app and can only call Vertex AI;
`raasta-build` builds the container from source (the default compute account may lack build permissions).

```sh
PROJECT=your-project-id
gcloud services enable run.googleapis.com cloudbuild.googleapis.com artifactregistry.googleapis.com aiplatform.googleapis.com
gcloud iam service-accounts create raasta-run --display-name "Raasta Cloud Run"
gcloud projects add-iam-policy-binding $PROJECT --member serviceAccount:raasta-run@$PROJECT.iam.gserviceaccount.com --role roles/aiplatform.user
gcloud iam service-accounts create raasta-build --display-name "Raasta Cloud Build"
gcloud projects add-iam-policy-binding $PROJECT --member serviceAccount:raasta-build@$PROJECT.iam.gserviceaccount.com --role roles/run.builder
```

Then deploy, and again after every change: `PROJECT=$PROJECT ./deploy.sh`. It prints the access link and keeps the
existing token on redeploys. New role grants can take a few minutes to apply; if the first build fails with a
`storage.objects.get` error, wait and rerun.

Why these flags: the WebSockets need the 60-minute timeout; call state lives in one process's memory, so exactly one
instance; `--min-instances=1` keeps that instance (and the demo data) alive between visits.
