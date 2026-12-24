"""
Centralised configuration loading.

WHY THIS FILE EXISTS:
Previously, environment variables were read with plain os.getenv() calls
scattered across files, and nothing ever loaded the .env file itself —
so GEMINI_API_KEY only worked if you manually exported it in your
terminal every session. This file fixes that by:

  1. Loading backend/.env automatically using python-dotenv, using an
     explicit path so it works no matter which folder you run the
     server from (this matters especially on Windows).
  2. Giving every other file ONE place to import settings from.
  3. Providing validate_config(), which is called before the server
     starts, so a missing API key produces one clear error message
     instead of a confusing failure on the first chat request.
"""

import os
import re
import sys
from pathlib import Path
from dotenv import load_dotenv

# backend/app/config.py -> parent is backend/app, parent.parent is backend/
# This gives us the absolute path to backend/.env regardless of the
# current working directory the server was launched from.
BACKEND_DIR = Path(__file__).resolve().parent.parent
ENV_PATH = BACKEND_DIR / ".env"

# Load the .env file if it exists. If it doesn't exist, this simply does
# nothing (no error) — validate_config() below is what catches a missing key.
load_dotenv(dotenv_path=ENV_PATH)

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()

# Which Gemini model app/llm.py calls. Kept configurable (rather than a
# hardcoded literal) so a future Google model retirement — exactly what
# took gemini-2.5-flash down in production — is a one-line environment
# variable change, not a code deploy.
GEMINI_MODEL_NAME = os.getenv("GEMINI_MODEL_NAME", "gemini-3.6-flash").strip()

# Shared secret required in the "X-Admin-API-Key" header on every /admin/*
# request (see app/auth.py). Simple pre-shared-key auth, not user accounts —
# appropriate for a single-operator MVP admin surface.
ADMIN_API_KEY = os.getenv("ADMIN_API_KEY", "").strip()

# Optional previous admin key, still accepted alongside ADMIN_API_KEY
# during a rotation so existing clients aren't locked out mid-rotation.
# Unset (the default) means no previous key is honoured. See README.md
# ("Rotating the admin key") for the full procedure.
ADMIN_API_KEY_PREVIOUS = os.getenv("ADMIN_API_KEY_PREVIOUS", "").strip()

# Default DB path is absolute (based on this file's location) rather than
# relative, so the database always lands in backend/restaurant.db no matter
# which folder you happen to run the server from. This matters especially
# on Windows, where users often run commands from unexpected directories.
_default_db_path = BACKEND_DIR / "restaurant.db"
DATABASE_URL = os.getenv("DATABASE_URL", f"sqlite:///{_default_db_path}").strip()

# Browser origins allowed to call this API (CORS), comma-separated.
# Defaults cover common local dev setups out of the box:
#   - localhost/127.0.0.1 on the ports a simple static-file server or
#     frontend dev server would typically use
#   - "null", the literal Origin value browsers send for a page opened
#     directly as a local file (e.g. double-clicking frontend/index.html,
#     as this project's README currently instructs)
# Before deploying, set ALLOWED_ORIGINS to your real frontend domain(s)
# and drop the localhost/"null" defaults.
_DEFAULT_ALLOWED_ORIGINS = (
    "http://localhost:3000,http://127.0.0.1:3000,"
    "http://localhost:5500,http://127.0.0.1:5500,"
    "http://localhost:8000,http://127.0.0.1:8000,"
    "null"
)
ALLOWED_ORIGINS = [
    origin.strip()
    for origin in os.getenv("ALLOWED_ORIGINS", _DEFAULT_ALLOWED_ORIGINS).split(",")
    if origin.strip()
]


def _is_credential_safe_origin(origin: str) -> bool:
    """Origins allowed to make CREDENTIALED (cookie-carrying) requests:
    https origins, plus http://localhost / http://127.0.0.1 for local
    development (browsers treat those as secure contexts). Never "null"
    (sent by file:// pages and sandboxed iframes — anyone can produce it),
    never "*", never plain-http remote origins."""
    from urllib.parse import urlparse

    if origin in ("null", "*"):
        return False
    parsed = urlparse(origin)
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment or not parsed.hostname:
        return False
    if parsed.scheme == "https":
        return True
    return parsed.scheme == "http" and parsed.hostname in ("localhost", "127.0.0.1")


# The subset of ALLOWED_ORIGINS honoured by the credentialed CORS layer
# for /admin, /auth and /signup (app/auth_cors.py) and by the Origin check
# on unauthenticated auth/signup POSTs (app/csrf.py). Derived — there is
# still exactly one origin allowlist to configure.
CREDENTIALED_ORIGINS = [o for o in ALLOWED_ORIGINS if _is_credential_safe_origin(o)]

# --- Trusted proxy / real client IP (Security & Production Hardening
# Audit finding C1) ---
# request.client.host (read by app/rate_limit.py and app/auth.py — see
# both modules' own docstrings) is populated by uvicorn's
# ProxyHeadersMiddleware, not by this app's code: uvicorn's
# --proxy-headers is already on by default (see the Dockerfile CMD,
# which doesn't pass --no-proxy-headers) and rewrites it from the
# X-Forwarded-For header, but ONLY when the immediate connecting peer's
# address is in --forwarded-allow-ips / the FORWARDED_ALLOW_IPS
# environment variable (uvicorn's own default: "127.0.0.1", i.e.
# trust nobody except a same-host reverse proxy). Behind Railway's edge,
# the connecting peer is Railway's own proxy, not 127.0.0.1, so with
# nothing configured, request.client.host is Railway's proxy address on
# every request, not the real visitor's — silently degrading every
# per-IP rate limiter (app/rate_limit.py) into one shared global bucket,
# and making the failed-admin-auth log (app/auth.py) show the proxy's
# address instead of an attacker's.
#
# This value is read here ONLY so validate_config() below can warn about
# an unsafe setting — app/config.py does not use it for anything at
# runtime, and setting it in backend/.env has no effect on uvicorn's own
# decision (uvicorn resolves it from a real process environment variable
# before this module is ever imported, so it must be exported in the
# actual shell/process environment locally, or set as a real Railway
# environment variable in production — both of which are already true
# for GEMINI_API_KEY/ADMIN_API_KEY today).
#
# Left UNSET by default (preserving today's behavior exactly): setting
# this to your confirmed trusted proxy IP(s) — never "*", which trusts
# whatever the ORIGINAL, unauthenticated client itself claims as the
# first hop in X-Forwarded-For — is a deployment-topology decision for
# whoever configures the real Railway service, not something this
# codebase can safely guess or default to.
FORWARDED_ALLOW_IPS = os.getenv("FORWARDED_ALLOW_IPS", "").strip()


def _parse_trusted_proxies(raw: str):
    """TRUSTED_PROXY_CIDRS: comma-separated IPs/CIDRs of the reverse
    proxies allowed to report the client's address via X-Forwarded-For
    (see app/client_ip.py). Invalid entries and catch-all ranges
    (0.0.0.0/0, ::/0) are rejected — never "trust everyone"."""
    import ipaddress

    networks, rejected = [], []
    for item in (part.strip() for part in raw.split(",")):
        if not item:
            continue
        try:
            network = ipaddress.ip_network(item, strict=False)
        except ValueError:
            rejected.append(item)
            continue
        if network.prefixlen == 0:
            rejected.append(item)
            continue
        networks.append(network)
    return networks, rejected


TRUSTED_PROXY_NETWORKS, TRUSTED_PROXY_REJECTED = _parse_trusted_proxies(os.getenv("TRUSTED_PROXY_CIDRS", ""))

# Directory for the rotating application log file (see
# app/logging_config.py). Defaults to backend/logs/, absolute for the
# same reason DATABASE_URL is: it should land in the same place no
# matter which folder the server was launched from.
LOG_DIR = Path(os.getenv("LOG_DIR", str(BACKEND_DIR / "logs"))).resolve()

# --- WhatsApp integration (Stage 3 Step 6B) ---
# All four are optional: WhatsApp is an opt-in feature (a restaurant
# only gets a phone_number_id mapping — see app/models.py:WhatsAppNumber
# — once an operator sets one up), so unlike GEMINI_API_KEY/
# ADMIN_API_KEY above, none of these are required at startup, and CI
# never needs real Meta credentials to run. Left unset, the webhook
# endpoints simply reject every request (fail closed — see
# app/routers/whatsapp.py) rather than the server refusing to start.

# The value Meta's webhook GET-verification request must present as
# hub.verify_token (see app/routers/whatsapp.py) — set this to whatever
# you enter as the "Verify token" when configuring the webhook in the
# Meta App Dashboard.
WHATSAPP_VERIFY_TOKEN = os.getenv("WHATSAPP_VERIFY_TOKEN", "").strip()

# Your Meta app's App Secret, used to verify the X-Hub-Signature-256
# HMAC-SHA256 header on every webhook POST (see app/routers/whatsapp.py)
# — proves a webhook request genuinely came from Meta before anything
# in it is trusted or touches the database.
WHATSAPP_APP_SECRET = os.getenv("WHATSAPP_APP_SECRET", "").strip()

# Access token used to call the Meta Graph "send message" API (see
# app/whatsapp_client.py). v1 uses one platform-wide token for every
# restaurant's WhatsApp number — see WhatsAppNumber in app/models.py for
# why no per-restaurant token is ever stored in the database.
WHATSAPP_ACCESS_TOKEN = os.getenv("WHATSAPP_ACCESS_TOKEN", "").strip()

# Graph API version to call, e.g. "v21.0". Kept configurable so a future
# Meta API version bump is a one-line env change, not a code change.
WHATSAPP_API_VERSION = os.getenv("WHATSAPP_API_VERSION", "v21.0").strip()

# --- Paddle webhook (Jantar SaaS Phase 4 — subscription provisioning) ---
# Optional, exactly like WHATSAPP_APP_SECRET above: Paddle billing is an
# opt-in integration (see app/routers/paddle.py), so this is not required
# at startup and CI never needs a real Paddle credential to run. Left
# unset, POST /webhooks/paddle simply rejects every request (fail closed
# — see app/paddle_webhooks.py) rather than the server refusing to start.
#
# Your Paddle webhook destination's signing secret (Paddle Dashboard >
# Developer Tools > Notifications > your webhook destination), used to
# verify the "Paddle-Signature" header (format "ts=...;h1=...") on every
# webhook POST — proves a request genuinely came from Paddle before
# anything in it is trusted or touches the database. This is a
# SERVER-SIDE-ONLY secret: unlike the Paddle client-side token used in
# frontend/pricing.html, it must never appear in frontend code or be
# logged.
PADDLE_WEBHOOK_SECRET = os.getenv("PADDLE_WEBHOOK_SECRET", "").strip()

# Signing secret for this platform's OWN short-lived checkout-authorization
# tokens (see app/paddle_checkout_tokens.py) — issued by
# POST /admin/restaurant/{id}/checkout-session and verified by
# app/paddle_webhooks.py before a webhook's custom_data.checkout_token is
# ever trusted to name a restaurant_id. Deliberately a SEPARATE secret
# from PADDLE_WEBHOOK_SECRET above, not a reuse of it: that one proves a
# request genuinely came from Paddle; this one proves a restaurant_id was
# genuinely authorized by OUR OWN backend for an authenticated admin —
# two different trust boundaries. Reusing one key for both would mean a
# Paddle-side rotation of their secret silently invalidates in-flight
# checkout tokens too, and a leak of either secret would compromise both
# guarantees at once. Optional, same fail-closed stance as
# PADDLE_WEBHOOK_SECRET: left unset, app/paddle_checkout_tokens.py simply
# never issues or verifies a valid token, so nothing trusts a forged one.
PADDLE_CHECKOUT_TOKEN_SECRET = os.getenv("PADDLE_CHECKOUT_TOKEN_SECRET", "").strip()

# --- Paddle environment and price ids (staging configuration) ---
# PADDLE_ENVIRONMENT selects which Paddle account this backend works with:
# "production" (the default — unchanged behaviour) or "sandbox" (staging
# only: test payments, never real money). It must match the Paddle
# webhook secret and the frontend's Paddle environment; the backend
# reports it to the checkout pages, which refuse to open a checkout if
# the two disagree.
#
# Price ids map Paddle prices to this platform's plans. In production
# they default to the three real, live monthly prices (unchanged). In
# sandbox there are NO defaults: all three PADDLE_PRICE_ID_* variables
# must be set to the sandbox account's own price ids, distinct, and none
# may be a live price id — otherwise the server refuses to start rather
# than charging (or mis-mapping) against the wrong Paddle account.
PADDLE_ENVIRONMENTS = ("production", "sandbox")
LIVE_PADDLE_PRICE_IDS = {
    "starter": "pri_01m2gvtqa1h6ecyq45nt61wkk8",
    "growth": "pri_01m2gw4307t3zt670b86mfzs5d",
    "pro": "pri_01m2gw98h023yskcr1cfw3qhw6",
}
_PRICE_ID_RE = re.compile(r"^pri_[a-z0-9]{26}$")


def resolve_paddle_price_ids(environment, environ):
    """Pure function (unit-tested): returns (price_ids, problems).
    price_ids is {} whenever there is any problem, so nothing can map or
    charge against a half-valid configuration."""
    problems = []
    if environment not in PADDLE_ENVIRONMENTS:
        return {}, [f"PADDLE_ENVIRONMENT must be one of {', '.join(PADDLE_ENVIRONMENTS)} (got {environment!r})."]
    ids = {}
    for plan, live_id in LIVE_PADDLE_PRICE_IDS.items():
        name = f"PADDLE_PRICE_ID_{plan.upper()}"
        value = (environ.get(name) or "").strip()
        if not value:
            if environment == "sandbox":
                problems.append(f"{name} is required when PADDLE_ENVIRONMENT=sandbox (use the sandbox account's price id).")
                continue
            value = live_id
        if not _PRICE_ID_RE.match(value):
            problems.append(f"{name} is not a valid Paddle price id (expected pri_ followed by 26 lowercase letters/digits).")
            continue
        if environment == "sandbox" and value in LIVE_PADDLE_PRICE_IDS.values():
            problems.append(f"{name} is a LIVE price id, but PADDLE_ENVIRONMENT=sandbox.")
            continue
        ids[plan] = value
    if not problems and len(set(ids.values())) != len(ids):
        problems.append("PADDLE_PRICE_ID_STARTER, _GROWTH and _PRO must all be different.")
    return ({} if problems else ids), problems


PADDLE_ENVIRONMENT = os.getenv("PADDLE_ENVIRONMENT", "production").strip().lower() or "production"
PADDLE_PRICE_IDS, PADDLE_CONFIG_PROBLEMS = resolve_paddle_price_ids(PADDLE_ENVIRONMENT, os.environ)

# --- Self-service signup / account activation (Jantar AI Phase 1) ---
# Server-side secret from which each activation link's token is derived:
#   token = HMAC-SHA256(ACTIVATION_TOKEN_SECRET,
#                       "activation:{pending_signup_id}:{activation_event_id}")
# (see app/account_provisioning.py). Deriving it — instead of storing it —
# is what lets every retry of the SAME logical activation email, by any
# worker, after any restart, re-render a byte-identical email (required
# for Resend's Idempotency-Key guarantee) while the database still only
# ever holds the token's hash. A database leak alone therefore yields no
# usable activation link. Deliberately its OWN secret, never a reuse of
# PADDLE_WEBHOOK_SECRET / PADDLE_CHECKOUT_TOKEN_SECRET / ADMIN_API_KEY.
# Optional and fail-closed: left unset, activation emails stay queued
# (nothing is sent, nothing is lost) until it is configured. Rotating it
# invalidates any activation link already emailed but not yet used.
ACTIVATION_TOKEN_SECRET = os.getenv("ACTIVATION_TOKEN_SECRET", "").strip()

# Public base URL of the static frontend (e.g. "https://jantarai.com"),
# used ONLY to build the links inside verification/activation/password-
# reset emails. No trailing slash. Deliberately has no default: a dev or
# staging deployment must never silently email links pointing at the
# production site. Left unset, those emails are not sent.
FRONTEND_BASE_URL = os.getenv("FRONTEND_BASE_URL", "").strip().rstrip("/")

# Batch 1, S3: FRONTEND_BASE_URL must be exactly one of the credentialed
# origins this backend trusts, and a Jantar production/staging frontend may
# only be configured on a backend in the matching Paddle environment — so a
# production backend can never email links to the staging site (which would
# send production activation/reset tokens to staging), and vice versa.
JANTAR_PRODUCTION_FRONTENDS = ("https://jantarai.com", "https://www.jantarai.com")
JANTAR_STAGING_FRONTENDS = ("https://staging.jantarai.com",)


def frontend_base_url_problems(url, credentialed_origins, paddle_environment):
    """Pure function (unit-tested): returns a list of problems, empty when
    FRONTEND_BASE_URL is unset (signup emails are then simply not sent)
    or consistent."""
    from urllib.parse import urlparse

    url = (url or "").strip().rstrip("/")
    if not url:
        return []
    parsed = urlparse(url)
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.path or parsed.params or parsed.query or parsed.fragment
        or parsed.username is not None or parsed.password is not None
    ):
        return ["FRONTEND_BASE_URL must be an origin such as https://jantarai.com "
                "(scheme and host only — no path, query or credentials)."]
    if parsed.scheme == "http" and parsed.hostname not in ("localhost", "127.0.0.1"):
        return ["FRONTEND_BASE_URL must use https (plain http is allowed only for localhost development)."]
    problems = []
    if url not in {origin.rstrip("/") for origin in credentialed_origins}:
        problems.append(
            f"FRONTEND_BASE_URL ({url}) is not in ALLOWED_ORIGINS as a credentialed origin: "
            "emailed links would open a site this backend does not trust. Add it to "
            "ALLOWED_ORIGINS or correct FRONTEND_BASE_URL."
        )
    if url in JANTAR_STAGING_FRONTENDS and paddle_environment != "sandbox":
        problems.append(
            "FRONTEND_BASE_URL is the staging frontend on a production backend "
            "(PADDLE_ENVIRONMENT is not sandbox). Use the production frontend URL here, "
            "or configure this backend as staging."
        )
    if url in JANTAR_PRODUCTION_FRONTENDS and paddle_environment != "production":
        problems.append(
            "FRONTEND_BASE_URL is the production frontend on a sandbox backend "
            "(PADDLE_ENVIRONMENT=sandbox). Use the staging frontend URL here."
        )
    return problems

# --- Signup anti-abuse (review fix M3; see app/signup_abuse.py) ---
# Platform-wide cap on signup-related emails per rolling hour, counted
# from the durable audit trail (holds across instances/restarts).
try:
    SIGNUP_EMAIL_HOURLY_BUDGET = max(1, int(os.getenv("SIGNUP_EMAIL_HOURLY_BUDGET", "200")))
except ValueError:
    SIGNUP_EMAIL_HOURLY_BUDGET = 200
# Optional Cloudflare Turnstile CAPTCHA (free). Both must be set to enable
# it; the site key is public, the secret key is server-side only.
TURNSTILE_SITE_KEY = os.getenv("TURNSTILE_SITE_KEY", "").strip()
TURNSTILE_SECRET_KEY = os.getenv("TURNSTILE_SECRET_KEY", "").strip()

# Runs the in-process periodic jobs (activation-email outbox sweep,
# abandoned-signup cleanup — see app/background_jobs.py). On by default;
# the test suite turns it off so tests drive those jobs explicitly.
BACKGROUND_JOBS_ENABLED = os.getenv("BACKGROUND_JOBS_ENABLED", "true").strip().lower() not in ("0", "false", "no")

# --- Widget CORS (Stage 4 Phase D) ---
# A single platform-level trusted origin — e.g. wherever the admin
# dashboard is hosted — always permitted against ANY restaurant's
# widget_key, regardless of that restaurant's own configured allowed
# origins (see app/widget_cors.py). This is orthogonal to, not a
# substitute for, the admin key an operator already needs to preview
# their own widget — it's not a per-restaurant grant.
#
# Currently inert: nothing in this codebase yet makes a cross-origin
# call from this origin (there is no admin-dashboard "preview my
# widget" feature yet — a later phase's concern). Included now so a
# future phase doesn't need to touch app/widget_cors.py again just to
# add it. Optional — leave unset until it's actually needed.
WIDGET_PREVIEW_ORIGIN = os.getenv("WIDGET_PREVIEW_ORIGIN", "").strip()

# The ONE restaurant the public demo chat (POST /chat, used by
# frontend/demo.html) may serve. Unset (the default): /chat is disabled
# and answers 404. There is deliberately no default id — the operator must
# name the demo restaurant explicitly, so a deployment can never expose a
# real customer's assistant, bookings, quota or branded emails through this
# unauthenticated endpoint. Real restaurants use their widget
# (/widget/{key}/chat) or WhatsApp instead.
def _parse_demo_chat_restaurant_id(raw):
    raw = (raw or "").strip()
    if not raw:
        return None, None
    if not re.fullmatch(r"[0-9]{1,18}", raw) or int(raw) < 1:  # ASCII digits only
        return None, "DEMO_CHAT_RESTAURANT_ID must be a positive integer restaurant id (or unset to disable /chat)."
    return int(raw), None


DEMO_CHAT_RESTAURANT_ID, DEMO_CHAT_CONFIG_PROBLEM = _parse_demo_chat_restaurant_id(
    os.getenv("DEMO_CHAT_RESTAURANT_ID")
)

# --- Booking confirmation email (Production Readiness: notifications) ---
# All optional — like the WhatsApp block above, this is opt-in: leaving
# RESEND_API_KEY/EMAIL_FROM unset simply means no confirmation email is
# ever sent (see app/booking_notifications.py), the same "silently
# inert, never a startup error" behaviour as an unconfigured WhatsApp
# number. Booking creation itself never depends on this being
# configured. Sent via Resend's HTTPS API (app/email_client.py) — no
# SMTP credentials involved.
RESEND_API_KEY = os.getenv("RESEND_API_KEY", "").strip()

# The "From" address confirmation emails are sent as. Required (alongside
# RESEND_API_KEY) for the feature to be considered configured — see
# app/email_client.py's is_email_configured().
EMAIL_FROM = os.getenv("EMAIL_FROM", "").strip()

# --- Error tracking (Sentry) ---
# Fully optional and off by default: leaving SENTRY_DSN unset means
# app/monitoring.py never calls sentry_sdk.init() at all, so nothing is
# collected and nothing is sent anywhere — see that module for the full
# privacy/scrubbing design. Set this to a real Sentry project DSN to
# turn on error tracking in any environment (local, Docker, production).
SENTRY_DSN = os.getenv("SENTRY_DSN", "").strip()

# Free-text label shown in the Sentry UI to tell environments apart
# (e.g. "production", "staging"). Purely cosmetic — never affects what
# is or isn't captured.
SENTRY_ENVIRONMENT = os.getenv("SENTRY_ENVIRONMENT", "production").strip()

# Fraction (0.0-1.0) of requests to sample for Sentry's performance
# tracing feature — separate from error capture, which always happens
# regardless of this value. Defaults to 0.0 (tracing off) because this
# task is about error tracking, not APM; raise it deliberately later if
# performance tracing is ever wanted.
try:
    SENTRY_TRACES_SAMPLE_RATE = float(os.getenv("SENTRY_TRACES_SAMPLE_RATE", "0.0"))
except ValueError:
    SENTRY_TRACES_SAMPLE_RATE = 0.0

# --- API docs gating (Security & Production Hardening Audit finding
# D1) ---
# /docs, /redoc, and /openapi.json are FastAPI's own default interactive
# documentation — reachable by anyone, unauthenticated, with no code
# change at all. This project's own README explicitly recommends /docs
# for local interactive testing and even for the Docker walkthrough
# ("try /docs"), so it stays ENABLED by default — turning it off
# out-of-the-box would break that already-documented workflow. Set
# DISABLE_DOCS=true in a real production environment (e.g. Railway) to
# turn it off there specifically.
#
# There is no other "development vs. production" flag anywhere in this
# codebase to key off instead — SENTRY_ENVIRONMENT above is a free-text
# label for Sentry's UI only, explicitly documented as cosmetic and
# never read anywhere else — so this is intentionally its own small,
# single-purpose switch rather than introducing a broader environment
# concept this project doesn't otherwise have.
DISABLE_DOCS = os.getenv("DISABLE_DOCS", "").strip().lower() in ("1", "true", "yes")

# --- Deployment environment (Receptionist Task 18) ---------------------------
# APP_ENV = development (default) | staging | production. Development keeps
# every zero-setup default (SQLite, /docs, warnings only). staging and
# production refuse to start on settings that are only safe on a laptop:
#   - DATABASE_URL must be PostgreSQL (the SQLite default lives inside the
#     container and is lost on every redeploy),
#   - ADMIN_API_KEY (and any ADMIN_API_KEY_PREVIOUS) at least 32 characters,
#   - ACTIVATION_TOKEN_SECRET (32+) and an https FRONTEND_BASE_URL set,
#   - WHATSAPP_APP_SECRET set whenever WHATSAPP_ACCESS_TOKEN is,
#   - PADDLE_WEBHOOK_SECRET set whenever PADDLE_CHECKOUT_TOKEN_SECRET is,
# and the interactive API docs are switched off. Opt-in on purpose: an
# existing deployment behaves exactly as before until APP_ENV is set.
APP_ENVIRONMENTS = ("development", "staging", "production")
APP_ENV = os.getenv("APP_ENV", "development").strip().lower() or "development"
IS_DEPLOYED_ENV = APP_ENV in ("staging", "production")
if IS_DEPLOYED_ENV:
    DISABLE_DOCS = True
MIN_DEPLOYED_SECRET_LENGTH = 32

# --- Platform-admin MFA (Receptionist Task 19; see app/mfa.py) ----------------
# MFA_ENCRYPTION_KEY encrypts TOTP secrets at rest (AES-256-GCM). Required (32+
# characters) when APP_ENV is staging/production. MFA_ENCRYPTION_KEY_PREVIOUS
# keeps already-enrolled authenticators readable during a key rotation. In
# development an unset key falls back to one derived from ADMIN_API_KEY.
MFA_ENCRYPTION_KEY = os.getenv("MFA_ENCRYPTION_KEY", "").strip()
MFA_ENCRYPTION_KEY_PREVIOUS = os.getenv("MFA_ENCRYPTION_KEY_PREVIOUS", "").strip()
# The shared static ADMIN_API_KEY is NOT a production sign-in: with APP_ENV
# staging/production it grants nothing, so super admins sign in individually
# with password + TOTP. ADMIN_API_KEY_BREAK_GLASS=true re-enables it for an
# emergency only -- every use is logged and audit-recorded. Leave it unset.
ADMIN_API_KEY_BREAK_GLASS = os.getenv("ADMIN_API_KEY_BREAK_GLASS", "").strip().lower() in ("1", "true", "yes")
STATIC_ADMIN_KEY_ALLOWED = (not IS_DEPLOYED_ENV) or ADMIN_API_KEY_BREAK_GLASS

# Outbound Gemini calls (Receptionist Task 18): without a timeout a hung
# request would hold a server worker thread indefinitely.
GEMINI_TIMEOUT_SECONDS = 30


def _database_host(database_url):
    from urllib.parse import urlparse
    try:
        return (urlparse(database_url).hostname or "").lower()
    except ValueError:
        return ""


def deployed_environment_problems(app_env, database_url, admin_api_key, admin_api_key_previous,
                                  activation_secret, frontend_base_url, whatsapp_access_token,
                                  whatsapp_app_secret, paddle_checkout_secret, paddle_webhook_secret,
                                  mfa_encryption_key=None, paddle_environment=None):
    """Settings that must never reach staging/production. Pure function so the
    rules are unit-tested without restarting the process. Never echoes a
    secret's value -- only which setting is wrong."""
    if app_env not in APP_ENVIRONMENTS:
        return [f"APP_ENV must be one of {', '.join(APP_ENVIRONMENTS)} (got {app_env!r})."]
    if app_env == "development":
        return []
    problems = []
    if not database_url.startswith(("postgresql://", "postgresql+psycopg2://", "postgres://")):
        problems.append(f"APP_ENV={app_env} requires DATABASE_URL to point at PostgreSQL. The SQLite default "
                        "lives inside the container and is lost on every redeploy.")
    if len(admin_api_key) < MIN_DEPLOYED_SECRET_LENGTH:
        problems.append(f"APP_ENV={app_env} requires ADMIN_API_KEY to be at least {MIN_DEPLOYED_SECRET_LENGTH} "
                        "characters (generate one with: python -c \"import secrets; print(secrets.token_urlsafe(32))\").")
    if admin_api_key_previous and len(admin_api_key_previous) < MIN_DEPLOYED_SECRET_LENGTH:
        problems.append(f"ADMIN_API_KEY_PREVIOUS must be at least {MIN_DEPLOYED_SECRET_LENGTH} characters, "
                        "or removed once the key rotation is complete.")
    if len(activation_secret) < MIN_DEPLOYED_SECRET_LENGTH:
        problems.append(f"APP_ENV={app_env} requires ACTIVATION_TOKEN_SECRET (at least "
                        f"{MIN_DEPLOYED_SECRET_LENGTH} characters) for signup and password-reset links.")
    if not frontend_base_url.startswith("https://"):
        problems.append(f"APP_ENV={app_env} requires FRONTEND_BASE_URL to be the https:// address of the "
                        "frontend (links in emails point there).")
    if whatsapp_access_token and not whatsapp_app_secret:
        problems.append("WHATSAPP_ACCESS_TOKEN is set but WHATSAPP_APP_SECRET is not: every incoming WhatsApp "
                        "webhook would be rejected as unsigned.")
    # Task 19: staging may never take live payments, production never sandbox ones.
    expected_paddle = "sandbox" if app_env == "staging" else "production"
    if paddle_environment is not None and paddle_environment != expected_paddle:
        problems.append(f"APP_ENV={app_env} requires PADDLE_ENVIRONMENT={expected_paddle} "
                        f"(got {paddle_environment!r}).")
    # Task 19: on Railway, staging must reach its database over the private
    # network (the ${{Postgres.DATABASE_URL}} reference), which is scoped to the
    # staging environment and cannot reach another environment's database. A
    # public proxy URL could be any environment's database, production included.
    if app_env == "staging" and _database_host(database_url).endswith((".proxy.rlwy.net", ".rlwy.net")):
        problems.append("APP_ENV=staging requires DATABASE_URL to be the private reference "
                        "${{Postgres.DATABASE_URL}} of the staging PostgreSQL service, not a public "
                        "Railway proxy address (which could point at any environment's database).")
    if mfa_encryption_key is not None and len(mfa_encryption_key) < MIN_DEPLOYED_SECRET_LENGTH:
        problems.append(f"APP_ENV={app_env} requires MFA_ENCRYPTION_KEY (at least {MIN_DEPLOYED_SECRET_LENGTH} "
                        "random characters): it encrypts platform admins' authenticator secrets.")
    if paddle_checkout_secret and not paddle_webhook_secret:
        problems.append("PADDLE_CHECKOUT_TOKEN_SECRET is set but PADDLE_WEBHOOK_SECRET is not: Paddle "
                        "subscription webhooks would all be rejected, so payments would never activate plans.")
    return problems


def validate_config():
    """
    Checks that all required configuration is present. Called once at
    server startup (see main.py). If something required is missing, we
    print a clear, actionable error message and exit immediately —
    rather than starting a server that will fail confusingly on the
    first real chat request.
    """
    problems = []

    if not GEMINI_API_KEY:
        problems.append(
            "GEMINI_API_KEY is missing.\n"
            f"  Expected it in: {ENV_PATH}\n"
            "  Fix: copy .env.example to .env and paste in your real Gemini API key.\n"
            "  Get one at: https://aistudio.google.com/apikey\n"
            "  Example .env content:\n"
            "    GEMINI_API_KEY=AIzaSyxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"
        )
    elif not GEMINI_API_KEY.startswith("AIza"):
        # Not a hard failure (key formats can change), but a useful sanity warning.
        print(
            "WARNING: GEMINI_API_KEY does not look like a typical Google AI key "
            "(expected it to start with 'AIza'). If chat requests fail with an "
            "authentication error, double-check the key in your .env file."
        )

    if not ADMIN_API_KEY:
        problems.append(
            "ADMIN_API_KEY is missing.\n"
            f"  Expected it in: {ENV_PATH}\n"
            "  Fix: add a long random secret to your .env file. Generate one with:\n"
            "    python -c \"import secrets; print(secrets.token_urlsafe(32))\"\n"
            "  Example .env content:\n"
            "    ADMIN_API_KEY=your-generated-secret-here"
        )
    elif len(ADMIN_API_KEY) < 16:
        # Not a hard failure, but a short/guessable secret defeats the point.
        print(
            "WARNING: ADMIN_API_KEY is shorter than 16 characters. Use a longer, "
            "randomly generated secret to protect the admin endpoints."
        )

    if ADMIN_API_KEY_PREVIOUS:
        if ADMIN_API_KEY_PREVIOUS == ADMIN_API_KEY:
            print(
                "WARNING: ADMIN_API_KEY_PREVIOUS is identical to ADMIN_API_KEY, "
                "so it has no effect. Remove it once a rotation is complete."
            )
        elif len(ADMIN_API_KEY_PREVIOUS) < 16:
            print(
                "WARNING: ADMIN_API_KEY_PREVIOUS is shorter than 16 characters. "
                "Use a long, randomly generated secret."
            )

    if FORWARDED_ALLOW_IPS.strip() == "*":
        # Not a hard failure — this may be a deliberate, informed choice
        # on some topologies — but "*" means uvicorn's ProxyHeadersMiddleware
        # trusts the FIRST (leftmost) entry in X-Forwarded-For, which on a
        # multi-hop path can be whatever the original, unauthenticated
        # client itself claimed, not a value any proxy actually vouched
        # for. See this file's FORWARDED_ALLOW_IPS comment above.
        print(
            "WARNING: FORWARDED_ALLOW_IPS is set to '*', which trusts ANY "
            "X-Forwarded-For value an inbound request supplies, including one "
            "an attacker sets directly if your app is ever reachable other "
            "than through your trusted proxy. Prefer listing your proxy's "
            "actual IP address(es) instead."
        )
    elif not FORWARDED_ALLOW_IPS:
        print(
            "NOTE: FORWARDED_ALLOW_IPS is not set (uvicorn defaults to trusting "
            "only 127.0.0.1). If this app runs behind a reverse proxy that isn't "
            "on the same host (e.g. Railway's edge), request.client.host — used "
            "for rate limiting (app/rate_limit.py) and failed-admin-auth logging "
            "(app/auth.py) — will reflect the proxy's address, not the real "
            "visitor's, until FORWARDED_ALLOW_IPS is set to that proxy's actual "
            "IP address(es). See backend/.env.example."
        )

    if TRUSTED_PROXY_REJECTED:
        print(
            "WARNING: TRUSTED_PROXY_CIDRS entries ignored as invalid or catch-all "
            f"({len(TRUSTED_PROXY_REJECTED)} entr{'y' if len(TRUSTED_PROXY_REJECTED) == 1 else 'ies'}). "
            "List only your reverse proxy's own address range(s)."
        )
    if not TRUSTED_PROXY_NETWORKS:
        print(
            "NOTE: TRUSTED_PROXY_CIDRS is not set, so X-Forwarded-For is ignored and "
            "rate limits key on the TCP peer address. Behind a reverse proxy that "
            "makes every visitor share one bucket — see backend/.env.example."
        )

    if not ACTIVATION_TOKEN_SECRET or not FRONTEND_BASE_URL:
        print(
            "NOTE: ACTIVATION_TOKEN_SECRET and/or FRONTEND_BASE_URL is not set. "
            "Self-service signup emails (verification, activation, password "
            "reset) will not be sent until both are configured. See "
            "backend/.env.example."
        )
    elif len(ACTIVATION_TOKEN_SECRET) < 32:
        print(
            "WARNING: ACTIVATION_TOKEN_SECRET is shorter than 32 characters. "
            "Use a long, randomly generated secret."
        )

    # Paddle environment / price ids: a wrong account or a half-configured
    # sandbox must stop the server, never run against the wrong prices.
    problems.extend(PADDLE_CONFIG_PROBLEMS)
    problems.extend(frontend_base_url_problems(FRONTEND_BASE_URL, CREDENTIALED_ORIGINS, PADDLE_ENVIRONMENT))
    if DEMO_CHAT_CONFIG_PROBLEM:
        problems.append(DEMO_CHAT_CONFIG_PROBLEM)
    problems.extend(deployed_environment_problems(
        APP_ENV, DATABASE_URL, ADMIN_API_KEY, ADMIN_API_KEY_PREVIOUS, ACTIVATION_TOKEN_SECRET, FRONTEND_BASE_URL,
        WHATSAPP_ACCESS_TOKEN, WHATSAPP_APP_SECRET, PADDLE_CHECKOUT_TOKEN_SECRET, PADDLE_WEBHOOK_SECRET,
        MFA_ENCRYPTION_KEY, PADDLE_ENVIRONMENT))
    if IS_DEPLOYED_ENV and ADMIN_API_KEY_BREAK_GLASS:
        print("WARNING: ADMIN_API_KEY_BREAK_GLASS is on: the shared static admin key grants super-admin access "
              "without MFA. Use only for an emergency, then remove it. Every use is audit-recorded.")
    if APP_ENV == "development" and (os.getenv("RAILWAY_ENVIRONMENT") or os.getenv("RAILWAY_ENVIRONMENT_NAME")):
        print("WARNING: running on Railway with APP_ENV unset (development). Set APP_ENV=production "
              "(or staging) so unsafe defaults are refused at startup. See backend/.env.example.")
    if PADDLE_ENVIRONMENT == "sandbox" and not PADDLE_CONFIG_PROBLEMS:
        print("NOTE: PADDLE_ENVIRONMENT=sandbox — Paddle test payments only (staging).")

    if problems:
        print("\n" + "=" * 70)
        print("STARTUP FAILED — configuration problem(s) found:")
        print("=" * 70)
        for i, problem in enumerate(problems, start=1):
            print(f"\n{i}. {problem}")
        print("\n" + "=" * 70 + "\n")
        sys.exit(1)
