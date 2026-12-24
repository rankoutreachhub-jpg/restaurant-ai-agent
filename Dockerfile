# Production image for the FastAPI backend.
#
# Build from the repository root:
#   docker build -t restaurant-ai-agent .
#
# Run (all configuration comes from real environment variables at
# runtime — no .env file is ever baked into this image; see
# backend/.env.example for the full list):
#   docker run -p 8000:8000 \
#     -e GEMINI_API_KEY=your-real-key \
#     -e ADMIN_API_KEY=your-real-admin-secret \
#     restaurant-ai-agent
#
# See README.md ("Docker") for the full walkthrough.

FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# Runs as a non-root user rather than the image's default root.
RUN useradd --create-home --uid 1000 --shell /usr/sbin/nologin appuser

WORKDIR /app

# Install dependencies first so this layer is only rebuilt when
# requirements.txt actually changes, not on every code change.
COPY backend/requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

# Application code and Alembic migrations only — no tests, dev-only
# dependencies, or a local .env file (see .dockerignore).
COPY --chown=appuser:appuser backend/app ./app
COPY --chown=appuser:appuser backend/alembic ./alembic
COPY --chown=appuser:appuser backend/alembic.ini ./alembic.ini
# Operator tools (Task 19): ops/platform_admin.py creates the first MFA
# super admin from a shell in the running container (railway ssh), where
# the private-network DATABASE_URL is reachable. No secrets in ops/.
COPY --chown=appuser:appuser backend/ops ./ops

# app/config.py resolves the SQLite file and the rotating log
# directory relative to this WORKDIR at runtime (backend/restaurant.db
# and backend/logs/ locally become /app/restaurant.db and /app/logs/
# here) — appuser needs permission to create both directly under /app.
RUN chown appuser:appuser /app

USER appuser

EXPOSE 8000

# Default port for local dev/docker-compose/CI (none of which set PORT).
# Railway (and other PaaS platforms that follow the same convention)
# inject their own PORT at container runtime, which overrides this
# default automatically — nothing else needs to change per-environment.
ENV PORT=8000

# Pure-Python health check — no curl/wget needed in the slim image.
# Reads PORT from the environment so this always probes whichever port
# Uvicorn actually bound to below, in every environment.
HEALTHCHECK --interval=30s --timeout=3s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:' + os.environ.get('PORT', '8000') + '/health', timeout=2)"]

# Applies pending migrations before every start — the single schema-
# management path for every environment (see app/main.py and README.md,
# "Database migrations"). If a migration fails, the container fails to
# start rather than serving traffic against a stale/broken schema.
#
# uvicorn's --proxy-headers is already ON by default (no --no-proxy-headers
# passed) — it rewrites request.client.host from X-Forwarded-For, but ONLY
# for a connecting peer listed in --forwarded-allow-ips / the
# FORWARDED_ALLOW_IPS env var (default: "127.0.0.1", i.e. trust nobody
# behind a proxy that isn't on the same host — see backend/.env.example
# for how to configure this correctly for Railway or another reverse
# proxy). Nothing here needs to change to support that — it's a plain
# environment variable, not a CLI flag, so it's set per-environment.
# --ws none (Hardening Batch 2): this app serves no WebSocket endpoints, so
# uvicorn's WebSocket support stays off. That removes an unused protocol
# surface and stops uvicorn 0.30 from importing the deprecated
# websockets.legacy API (removed in a future websockets release).
CMD ["sh", "-c", "alembic upgrade head && uvicorn app.main:app --host 0.0.0.0 --port $PORT --ws none"]
