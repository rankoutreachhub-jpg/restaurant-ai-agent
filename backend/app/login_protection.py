"""
Lockout-safe failed-sign-in protection (review fix M1).

The problem it solves: a limiter keyed on the email alone lets anyone who
knows an owner's email lock that owner out just by failing to sign in as
them. The rules here:

  1. Only FAILED attempts count — a successful sign-in is never counted.
  2. Failures are limited per (email, client IP) — an attacker's failures
     from their own address cannot block the owner's address — and, more
     loosely, per email across all addresses (bounds distributed guessing).
  3. Trusted devices: after any successful sign-in (login or activation)
     the browser receives a random `__Host-device` cookie (HttpOnly,
     Secure, SameSite=Lax, Path=/, no Domain; 90 days; only its sha256 is
     stored, in TrustedDevice). A request presenting a valid device cookie
     FOR THAT SAME ACCOUNT is exempt from both failure limits above AND
     from the per-IP sign-in request limiter, so an owner is never locked
     out of a browser they have used before, however many requests an
     attacker sends — even from the same IP. The password is always
     verified; untrusted browsers remain subject to every limit.
  4. Password reset and logout-all revoke the account's trusted devices.

Responses stay uniform: an unknown email accrues failures and is limited
exactly like a known one, so a 429 reveals nothing about account existence.

Residual risk (documented, accepted): while an account is under active
attack, a sign-in from a BRAND-NEW browser of the real owner can be
limited for up to 15 minutes. Signing in from any previously used browser
is unaffected.
"""

import hashlib
import secrets
from datetime import timedelta
from typing import Optional

from fastapi import HTTPException, Request, Response, status
from sqlalchemy import delete
from sqlalchemy.orm import Session

from . import models
from .client_ip import client_ip
from .rate_limit import login_failure_email_ip_limiter, login_failure_email_limiter, login_ip_rate_limiter
from .signup_abuse import captcha_enabled, captcha_passes
from .signup_tokens import utcnow

DEVICE_COOKIE_NAME = "__Host-device"
DEVICE_LIFETIME = timedelta(days=90)


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _keys(request: Request, email: str) -> tuple[str, str]:
    return f"email-ip:{email}|{client_ip(request)}", f"email:{email}"


def trusted_device_for(db: Session, request: Request, user: Optional[models.AdminUser]) -> Optional[models.TrustedDevice]:
    value = request.cookies.get(DEVICE_COOKIE_NAME)
    if user is None or not value or len(value) > 200:
        return None
    device = db.query(models.TrustedDevice).filter(models.TrustedDevice.device_hash == _hash(value)).first()
    if device is None or device.admin_user_id != user.id or device.expires_at <= utcnow():
        return None
    return device


SIGN_IN_CHALLENGE_REQUIRED = "sign_in_challenge_required"


def ensure_sign_in_allowed(
    db: Session, request: Request, email: str, user: Optional[models.AdminUser],
    captcha_token: Optional[str] = None,
) -> Optional[models.TrustedDevice]:
    """Raises 429 if this (untrusted) browser may not attempt a sign-in for
    this email right now. Returns the trusted device, if the request
    presented one valid for this account (and is therefore exempt).

    Hardening Batch 2 (B2-1): once the per-IP failure limit is reached,
    a sign-in that passes the Turnstile challenge (when Turnstile is
    configured) may still proceed — behind a proxy that per-IP bucket is
    shared by every visitor, so without this any script could stop every
    owner on a new browser from signing in. The per-(email, IP) and
    per-email failure limits below are NEVER bypassed, so targeted password
    guessing stays limited. Without Turnstile the 429 is unchanged."""
    device = trusted_device_for(db, request, user)
    if device is not None:
        return device
    # The per-IP limiter applies only to untrusted browsers and counts only
    # FAILED sign-ins (Hardening Batch 2, B2-1): behind a proxy every
    # visitor shares one IP, so counting successful sign-ins let ordinary
    # traffic — or anyone — exhaust it and keep everybody out.
    ip = client_ip(request)
    if login_ip_rate_limiter.is_limited(ip):
        if not captcha_enabled():
            login_ip_rate_limiter.throttle(ip, path=request.url.path, log_key=ip)
        elif not captcha_passes(captcha_token, ip):
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=SIGN_IN_CHALLENGE_REQUIRED,
                headers={"Retry-After": str(login_ip_rate_limiter.window_seconds)},
            )
    email_ip_key, email_key = _keys(request, email)
    if login_failure_email_ip_limiter.is_limited(email_ip_key) or login_failure_email_limiter.is_limited(email_key):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many failed sign-in attempts. Please wait a few minutes and try again.",
            headers={"Retry-After": "900"},
        )
    return None


def record_sign_in_failure(request: Request, email: str, device: Optional[models.TrustedDevice]) -> None:
    if device is not None:
        return
    email_ip_key, email_key = _keys(request, email)
    login_ip_rate_limiter.record(client_ip(request))
    login_failure_email_ip_limiter.record(email_ip_key)
    login_failure_email_limiter.record(email_key)


def remember_device(
    db: Session, response: Response, user: models.AdminUser, device: Optional[models.TrustedDevice]
) -> None:
    """After a successful sign-in: refresh the presented device, or mint a
    new one and set its cookie. Caller commits."""
    now = utcnow()
    if device is not None:
        device.last_used_at = now
        return
    value = secrets.token_urlsafe(32)
    db.add(models.TrustedDevice(
        admin_user_id=user.id, device_hash=_hash(value), created_at=now, last_used_at=now,
        expires_at=now + DEVICE_LIFETIME,
    ))
    response.set_cookie(
        DEVICE_COOKIE_NAME, value, max_age=int(DEVICE_LIFETIME.total_seconds()),
        path="/", secure=True, httponly=True, samesite="lax",
    )


def revoke_trusted_devices(db: Session, admin_user_id: int) -> int:
    """Password reset / logout-all: no browser stays trusted. Caller commits."""
    return db.execute(
        delete(models.TrustedDevice)
        .where(models.TrustedDevice.admin_user_id == admin_user_id)
        .execution_options(synchronize_session=False)
    ).rowcount
