"""
Simple in-memory rate limiting.

MVP approach: a fixed-window request counter per client IP, held in a
plain dict in process memory — no Redis or other external service.
This is intentionally simple, matching app/auth.py's approach to admin
auth, and is enough to blunt casual abuse of a single-process
deployment:
  - /chat calls cost real money (the Gemini API), so it's kept tight
    enough to stop scripted abuse without bothering a normal customer
    having a real conversation.
  - /admin/* is throttled mainly to blunt brute-forcing or flooding of
    the admin API key, on top of the auth check in app/auth.py.

KNOWN LIMITATION: state is per-process and in memory, so it only holds
the stated limit correctly when the app runs as a single worker
process. Running multiple uvicorn/gunicorn workers (or instances behind
a load balancer) gives each process its own counters, so the effective
limit becomes max_requests times the number of processes. Fine for
this MVP's single-process deployment; a shared store (e.g. Redis) would
be needed to enforce a true global limit across multiple processes.

Stage 3 Step 6B generalizes the key a limiter buckets on: originally
every limiter was hardcoded to client IP (request.client.host). The
core counting logic now lives in check(key), keyed by any string;
__call__(request) — the FastAPI-dependency shape /chat and /admin still
use — just derives that string via an injectable key_func, defaulting
to the original client-IP behavior so chat_rate_limiter/admin_rate_limiter
are completely unchanged. WhatsApp message processing (app/
whatsapp_processing.py) runs inside a BackgroundTasks callback, not a
FastAPI request handler, so it has no Request to depend on — it calls
whatsapp_rate_limiter.check(...) directly with a key built from
phone_number_id + the customer's phone number instead.
"""

import hashlib
import logging
import re
import time
from collections import defaultdict
from threading import Lock
from typing import Callable, Optional

from fastapi import HTTPException, Request, status

from .client_ip import client_ip

logger = logging.getLogger(__name__)

# Upper bound on tracked keys before expired ones are swept (B2-1).
MAX_TRACKED_KEYS = 50_000


def _client_ip_key(request: Request) -> str:
    # The real client address, recovered from X-Forwarded-For ONLY when the
    # TCP peer is an explicitly trusted proxy (app/client_ip.py); otherwise
    # the peer address itself, exactly as before.
    return client_ip(request)


class RateLimiter:
    """Raises 429 once a caller exceeds max_requests within a rolling
    window_seconds, identified by an arbitrary string key.

    Used two ways:
      - As a FastAPI dependency (`Depends(some_limiter)`), which derives
        the key from the Request via key_func (defaults to client IP —
        the original, unchanged behavior for chat_rate_limiter and
        admin_rate_limiter).
      - Directly, via check(key), for callers with no Request object at
        all (WhatsApp background processing) — see whatsapp_rate_limiter
        below and app/whatsapp_processing.py.
    """

    def __init__(
        self,
        max_requests: int,
        window_seconds: int,
        name: str,
        key_func: Optional[Callable[[Request], str]] = None,
    ):
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self.name = name
        self.key_func = key_func or _client_ip_key
        self._hits: dict[str, list[float]] = defaultdict(list)
        self._lock = Lock()

    def reset(self) -> None:
        """Clears all tracked hits. Used by tests to isolate cases."""
        with self._lock:
            self._hits.clear()

    def check(self, key: str, path: str = "", log_key: Optional[str] = None) -> None:
        """Core rate-limit check, keyed by an explicit string — usable
        with no Request object in scope at all. Raises HTTPException
        (429) once `key` exceeds max_requests within window_seconds.

        log_key controls what (if anything) identifies the throttled
        caller in the log line — pass it explicitly only when the key is
        safe to log (e.g. a client IP, as __call__ does below). Left as
        None (the default), nothing beyond the limiter name and path is
        logged — the safe default for a caller like
        whatsapp_rate_limiter, whose key contains a customer phone
        number that must never be logged (see app/whatsapp_processing.py)."""
        now = time.monotonic()
        window_start = now - self.window_seconds

        with self._lock:
            self._sweep_if_large(window_start)
            hits = self._hits[key]
            while hits and hits[0] < window_start:
                hits.pop(0)

            if len(hits) >= self.max_requests:
                # Log the fact of the throttle (limiter, [client,] path) as
                # a security/abuse-relevant event — never any header or body.
                if log_key is not None:
                    logger.warning(
                        "Rate limit exceeded (limiter=%s client=%s path=%s)",
                        self.name, log_key, path,
                    )
                else:
                    logger.warning(
                        "Rate limit exceeded (limiter=%s path=%s)",
                        self.name, path,
                    )
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail=f"Rate limit exceeded: max {self.max_requests} requests "
                           f"per {self.window_seconds} seconds. Please try again shortly.",
                    headers={"Retry-After": str(self.window_seconds)},
                )

            hits.append(now)

    def is_limited(self, key: str) -> bool:
        """True if `key` has already reached max_requests in the window.
        Records nothing — pair with record() to count only the events
        that should count (e.g. FAILED logins, never successful ones)."""
        window_start = time.monotonic() - self.window_seconds
        with self._lock:
            hits = self._hits.get(key)  # reading never creates an entry
            if not hits:
                return False
            while hits and hits[0] < window_start:
                hits.pop(0)
            if not hits:
                del self._hits[key]
                return False
            return len(hits) >= self.max_requests

    def record(self, key: str) -> None:
        now = time.monotonic()
        with self._lock:
            self._sweep_if_large(now - self.window_seconds)
            self._hits[key].append(now)

    def _sweep_if_large(self, window_start: float) -> None:
        """Hardening Batch 2 (B2-1): keys come from emails, IPs and
        credentials callers choose, so a flood of distinct keys must not
        grow memory forever. Once the table is large, drop every key with
        no hit inside the current window (nothing it could still limit).
        Caller holds the lock."""
        if len(self._hits) <= MAX_TRACKED_KEYS:
            return
        for stale in [k for k, h in self._hits.items() if not h or h[-1] < window_start]:
            del self._hits[stale]

    def throttle(self, key: str, path: str = "", log_key: Optional[str] = None) -> None:
        """Raises the same 429 as check() would, without recording a hit."""
        if self.is_limited(key):
            self._raise_limited(path, log_key)

    def _raise_limited(self, path: str, log_key: Optional[str]) -> None:
        if log_key is not None:
            logger.warning("Rate limit exceeded (limiter=%s client=%s path=%s)", self.name, log_key, path)
        else:
            logger.warning("Rate limit exceeded (limiter=%s path=%s)", self.name, path)
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Rate limit exceeded: max {self.max_requests} requests "
                   f"per {self.window_seconds} seconds. Please try again shortly.",
            headers={"Retry-After": str(self.window_seconds)},
        )

    def __call__(self, request: Request) -> None:
        # Original behavior, byte for byte: the client IP is safe to log,
        # so it's passed as log_key exactly as it always was.
        key = self.key_func(request)
        self.check(key, path=request.url.path, log_key=key)


# 10 messages/minute per IP: generous for a real conversation, tight
# enough to stop a script from running up the Gemini bill.
chat_rate_limiter = RateLimiter(max_requests=10, window_seconds=60, name="chat")

# Hardening Batch 2 (B2-1). Behind a proxy whose client address can't be
# trusted (Railway without TRUSTED_PROXY_CIDRS), every visitor shares ONE
# IP bucket, so a per-IP admin limit let any anonymous caller throttle every
# tenant's dashboard. Requests that present a HIGH-ENTROPY credential — a
# scoped admin key (ra_<16 hex>.<256-bit secret>) or a session token
# (256 bits) — are therefore limited per credential: guessing such a value
# is infeasible, so a fresh bucket per guess gains an attacker nothing, and
# a valid user is limited only by their own traffic. Everything else — no
# credential, a malformed one, or the operator-chosen (possibly weak)
# superadmin ADMIN_API_KEY — stays on the per-IP bucket, so brute-force
# limiting of guessable keys is unchanged. Only a hash of the credential
# is kept as the key, never the value itself.
_SCOPED_ADMIN_KEY_RE = re.compile(r"^ra_[0-9a-f]{16}\.[A-Za-z0-9_-]{43}$")
# Session cookie: "{prefix}_{32 hex}.{256-bit secret}" (app/sessions.py).
_SESSION_TOKEN_RE = re.compile(r"^[a-z]+_[0-9a-f]{32}\.[A-Za-z0-9_-]{43}$")


def _admin_key(request: Request) -> str:
    presented = request.headers.get("x-admin-api-key")
    if presented is not None:
        if _SCOPED_ADMIN_KEY_RE.match(presented):
            return "admin-key:" + hashlib.sha256(presented.encode()).hexdigest()[:32]
        return _client_ip_key(request)
    session = request.cookies.get("__Host-session")
    if session and _SESSION_TOKEN_RE.match(session):
        return "session:" + hashlib.sha256(session.encode()).hexdigest()[:32]
    return _client_ip_key(request)


class _AdminRateLimiter(RateLimiter):
    def __call__(self, request: Request) -> None:
        key = self.key_func(request)
        # Log the client address, never the credential-derived key.
        self.check(key, path=request.url.path, log_key=_client_ip_key(request))


# 30 requests/minute per credential (or per IP, see above) across all
# /admin/* routes: a real admin doing bulk edits won't hit this, but it
# bounds brute-force/flood attempts against the admin API key.
admin_rate_limiter = _AdminRateLimiter(max_requests=30, window_seconds=60, name="admin", key_func=_admin_key)

# 10 messages/minute per (phone_number_id, customer phone number): the
# same budget as chat_rate_limiter and for the same reason (Gemini costs
# real money), just keyed by the WhatsApp identity pair instead of an IP
# — see app/whatsapp_processing.py, which calls .check(key) directly
# since it runs outside any FastAPI request/dependency context.
whatsapp_rate_limiter = RateLimiter(max_requests=10, window_seconds=60, name="whatsapp")


def _widget_chat_key(request: Request) -> str:
    # widget_key first, so one restaurant's budget can never be shared
    # with or drained by another restaurant's traffic — the IP suffix
    # additionally means one abusive visitor can't exhaust an entire
    # restaurant's own quota and lock out that restaurant's other
    # genuine customers. Same composite-key shape as WhatsApp's own
    # (phone_number_id, customer phone) key above, for the same reason.
    widget_key = request.path_params.get("widget_key", "unknown")
    return f"{widget_key}:{_client_ip_key(request)}"


# 10 messages/minute per (widget_key, client IP) — same budget as
# chat_rate_limiter/whatsapp_rate_limiter and for the same reason
# (Gemini costs real money). Unlike whatsapp_rate_limiter, this IS used
# as a normal FastAPI dependency (Depends(widget_chat_rate_limiter)) —
# app/routers/widget.py's chat route is a plain synchronous request
# handler, not a BackgroundTasks callback, so it has a real Request to
# derive path_params from, the same way chat_rate_limiter/
# admin_rate_limiter already do via key_func. Deliberately a separate
# instance from chat_rate_limiter — completely independent counters, so
# widget traffic can never affect legacy /chat's own budget or vice versa.
widget_chat_rate_limiter = RateLimiter(
    max_requests=10, window_seconds=60, name="widget_chat", key_func=_widget_chat_key
)

# 30 requests/minute per (widget_key, client IP) — the public
# GET .../widget-config endpoint (app/routers/widget.py) had no rate
# limiting at all (Security & Production Hardening Audit finding D2).
# It's comparatively cheap (one DB row lookup, no Gemini call), so it
# gets a more generous budget than widget_chat_rate_limiter's 10/min,
# while still bounding unlimited automated probing/scraping. Reuses
# _widget_chat_key directly — its logic (widget_key from path_params +
# client IP) is exactly what this route needs too, and the name
# predating this second use isn't worth a rename just for that. Like
# every other limiter in this file, this is its OWN independent
# instance/counter: a burst of config fetches must never eat into a
# widget's separate chat budget, or vice versa.
widget_config_rate_limiter = RateLimiter(
    max_requests=30, window_seconds=60, name="widget_config", key_func=_widget_chat_key
)

# --- Phase 1: signup / authentication (app/routers/signup.py,
# app/routers/auth_login.py) ---
# Per-IP limiters are FastAPI dependencies like admin_rate_limiter. The
# per-email limiters are called via .check(key) with the default
# log_key=None, because their key is an email address (PII) that must
# never be logged. A per-email 429 says only "recent requests named this
# address" — never whether an account exists — so it is not an
# enumeration signal. Same documented single-process limitation as every
# limiter in this module (see the module docstring).
signup_ip_rate_limiter = RateLimiter(max_requests=10, window_seconds=600, name="signup_ip")
signup_email_rate_limiter = RateLimiter(max_requests=3, window_seconds=3600, name="signup_email")
login_ip_rate_limiter = RateLimiter(max_requests=10, window_seconds=60, name="login_ip")
# Review fix M1: FAILED sign-ins only (via is_limited()/record(); a
# successful sign-in is never counted). Per (email, client IP) so an
# attacker's failures from their own address cannot block the owner's;
# plus a looser per-email cap across all addresses. A browser presenting a
# valid trusted-device cookie for the account is exempt from both (see
# app/login_protection.py), so guessing an owner's email can never lock
# the owner out of a browser they have signed in from before.
login_failure_email_ip_limiter = RateLimiter(max_requests=10, window_seconds=900, name="login_failure_email_ip")
login_failure_email_limiter = RateLimiter(max_requests=30, window_seconds=900, name="login_failure_email")
password_reset_email_rate_limiter = RateLimiter(max_requests=3, window_seconds=3600, name="password_reset_email")
token_submit_ip_rate_limiter = RateLimiter(max_requests=20, window_seconds=600, name="token_submit_ip")
# Password-reset REQUESTS get their own per-IP bucket (B2-1): they used to
# share login_ip, so spamming reset requests blocked every sign-in.
password_reset_ip_rate_limiter = RateLimiter(max_requests=10, window_seconds=60, name="password_reset_ip")


def failures_only(limiter: RateLimiter):
    """FastAPI dependency (B2-1) for the single-use TOKEN endpoints.

    Tokens are 256-bit random values, so this limit has no role against
    guessing — it only slows scanners. Behind a proxy every visitor shares
    one IP bucket, so a limit that rejected requests up front let anyone
    block every real user's verification, activation or reset link with a
    handful of junk requests. Instead:
      - a request is always processed, so a VALID token always works;
      - only FAILED requests (any 4xx except 429) are counted per IP, and
        a failure beyond the limit is answered 429 instead of its usual
        error — invalid submissions are still throttled and logged."""
    def dependency(request: Request):
        key = limiter.key_func(request)
        try:
            yield
        except HTTPException as exc:
            if 400 <= exc.status_code < 500 and exc.status_code != 429:
                over_limit = limiter.is_limited(key)
                limiter.record(key)
                if over_limit:
                    limiter._raise_limited(request.url.path, key)
            raise
    return dependency


token_submit_failures = failures_only(token_submit_ip_rate_limiter)

# Receptionist Task 19: MFA code attempts per client IP (on top of the durable
# per-user lockout in app/mfa.py).
mfa_ip_rate_limiter = RateLimiter(max_requests=10, window_seconds=60, name="mfa_ip")

ALL_RATE_LIMITERS = (
    mfa_ip_rate_limiter,
    chat_rate_limiter, admin_rate_limiter, whatsapp_rate_limiter,
    widget_chat_rate_limiter, widget_config_rate_limiter,
    signup_ip_rate_limiter, signup_email_rate_limiter,
    login_ip_rate_limiter, login_failure_email_ip_limiter, login_failure_email_limiter,
    password_reset_email_rate_limiter, token_submit_ip_rate_limiter, password_reset_ip_rate_limiter,
)
