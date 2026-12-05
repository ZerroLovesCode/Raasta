FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:0.11.2 /uv /usr/local/bin/uv
WORKDIR /app

# Dependencies first (cached layer), exactly as locked in uv.lock; no dev tools.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
ENV PATH="/app/.venv/bin:$PATH"

COPY . .
# Cloud Run sets $PORT. Data lives in data/db.json inside the container (reset on restart; seeded from seed.json).
CMD exec uvicorn app:app --host 0.0.0.0 --port ${PORT:-8080}
