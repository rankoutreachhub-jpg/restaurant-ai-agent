"""
Anti-abuse controls for the public signup endpoints (review fix M3).

The threat: the unauthenticated signup form makes Jantar AI send an email
to whatever address is typed in, so it can be abused to email-bomb third
parties and damage the sending domain's reputation. Layers, cheapest
first — none adds a paid dependency:

  1. Honeypot: a hidden form field ("website") real users never see or
     fill. A request that fills it is accepted with the normal uniform
     response, but nothing is created and no email is sent.
  2. Per-IP and per-email rate limits (app/rate_limit.py; IP resolved via
     trusted proxies only — app/client_ip.py).
  3. Global hourly budget of signup-related emails, counted from the
     durable audit trail so it holds across every instance and restart.
     When exhausted, every caller gets the same 503 BEFORE any account
     lookup, so it can never reveal whether an email is known.
  4. Optional Cloudflare Turnstile CAPTCHA (free) on signup creation —
     the one endpoint that emails an arbitrary NEW address. Off until
     TURNSTILE_SECRET_KEY/TURNSTILE_SITE_KEY are configured; when on, it
     fails closed (a missing/invalid token or an unreachable verifier is a
     rejection). Resend endpoints only ever email addresses that already
     passed it, and are limited per email, per IP and by the budget.
"""

import logging
from datetime import timedelta

import httpx
from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from . import config, models
from .signup_tokens import utcnow

logger = logging.getLogger(__name__)

TURNSTILE_VERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"
TURNSTILE_TIMEOUT_SECONDS = 5.0

EMAIL_SENDING_ACTIONS = (
    "signup.created",
    "signup.deduplicated",
    "signup.verification_resent",
    "signup.activation_resend_requested",
)


def enforce_global_email_budget(db: Session) -> None:
    since = utcnow() - timedelta(hours=1)
    sent = (
        db.query(models.AuditEvent)
        .filter(models.AuditEvent.action.in_(EMAIL_SENDING_ACTIONS), models.AuditEvent.created_at >= since)
        .count()
    )
    if sent >= config.SIGNUP_EMAIL_HOURLY_BUDGET:
        logger.warning("Signup email budget exhausted (limit=%s per hour)", config.SIGNUP_EMAIL_HOURLY_BUDGET)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="We're receiving an unusual number of requests. Please try again in a little while.",
            headers={"Retry-After": "900"},
        )


def captcha_enabled() -> bool:
    return bool(config.TURNSTILE_SECRET_KEY and config.TURNSTILE_SITE_KEY)


def _siteverify(form: dict) -> dict:
    response = httpx.post(TURNSTILE_VERIFY_URL, data=form, timeout=TURNSTILE_TIMEOUT_SECONDS)
    response.raise_for_status()
    return response.json()


def captcha_passes(token, remote_ip: str) -> bool:
    if not captcha_enabled():
        return True
    if not isinstance(token, str) or not token.strip():
        return False
    try:
        result = _siteverify({"secret": config.TURNSTILE_SECRET_KEY, "response": token, "remoteip": remote_ip})
    except Exception:  # any verifier failure is a rejection (fail closed)
        logger.warning("Turnstile verification unavailable; rejecting (fail closed)")
        return False
    return isinstance(result, dict) and result.get("success") is True
