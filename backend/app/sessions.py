"""
Database-backed, revocable login sessions + their cookies (Phase 1).

A session credential is "{session_id}.{secret}" — the same opaque shape
app/admin_keys.py uses for API keys. session_id is a non-secret indexed
lookup handle; only sha256(secret) is stored (AdminSession.
session_secret_hash), compared in constant time. The credential lives only
in the `__Host-session` cookie: HttpOnly (unreadable by page JavaScript,
so XSS cannot exfiltrate it), Secure, SameSite=Lax, Path=/, no Domain
attribute (the `__Host-` prefix makes browsers enforce that, so no sibling
subdomain can set or overwrite it).

Server-side revocation is real, not cookie-clearing: every authenticated
request re-checks the row's revoked_at and expires_at, so logout,
logout-all, and password reset take effect immediately for every copy of
the credential, wherever it is — clearing the browser cookie is only an
additional courtesy, never the mechanism.

A session is rejected if ANY of these hold: unknown session_id, wrong
secret, revoked, expired, admin user deactivated, or created before the
user's password_updated_at (independent backstop to revoke_all_sessions).

Secure cookies over plain http://localhost: current Chrome, Firefox and
Safari treat localhost as a secure context and accept Secure cookies
there, so local development needs no insecure fallback — and none exists.
"""

import hashlib
import logging
import secrets
from datetime import timedelta
from typing import Optional

from fastapi import Response
from sqlalchemy import update
from sqlalchemy.orm import Session

from . import models
from .signup_tokens import utcnow

logger = logging.getLogger(__name__)

SESSION_COOKIE_NAME = "__Host-session"
CSRF_COOKIE_NAME = "__Host-csrf_token"
CSRF_HEADER_NAME = "X-CSRF-Token"

SESSION_LIFETIME = timedelta(hours=24)
SESSION_MAX_AGE_SECONDS = int(SESSION_LIFETIME.total_seconds())

# last_seen_at is informational only; throttled so an active dashboard
# doesn't turn every request into a database write.
_LAST_SEEN_WRITE_INTERVAL = timedelta(minutes=5)
_USER_AGENT_MAX_LENGTH = 200

_SESSION_ID_PREFIX = "sess"


def _hash_secret(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def _truncate_user_agent(user_agent: Optional[str]) -> Optional[str]:
    if not user_agent:
        return None
    return user_agent[:_USER_AGENT_MAX_LENGTH]


def create_session(
    db: Session, admin_user: models.AdminUser, user_agent: Optional[str] = None
) -> tuple[str, models.AdminSession]:
    """Adds a new session row (caller commits) and returns
    (cookie_value, row). The cookie value is the only place the secret
    ever exists in plaintext."""
    session_id = f"{_SESSION_ID_PREFIX}_{secrets.token_hex(16)}"
    secret = secrets.token_urlsafe(32)
    now = utcnow()
    row = models.AdminSession(
        session_id=session_id,
        session_secret_hash=_hash_secret(secret),
        admin_user_id=admin_user.id,
        created_at=now,
        expires_at=now + SESSION_LIFETIME,
        last_seen_at=now,
        user_agent=_truncate_user_agent(user_agent),
    )
    db.add(row)
    return f"{session_id}.{secret}", row


def resolve_session(
    db: Session, cookie_value: Optional[str]
) -> Optional[tuple[models.AdminSession, models.AdminUser]]:
    """Returns (session, admin_user) for a currently valid session
    credential, else None. Never raises for an invalid credential."""
    if not cookie_value or "." not in cookie_value:
        return None
    session_id, _, secret = cookie_value.partition(".")
    if not session_id.startswith(_SESSION_ID_PREFIX + "_") or not secret:
        return None

    row = db.query(models.AdminSession).filter(models.AdminSession.session_id == session_id).first()
    if row is None:
        return None
    if not secrets.compare_digest(_hash_secret(secret), row.session_secret_hash):
        return None

    now = utcnow()
    if row.revoked_at is not None or row.expires_at <= now:
        return None

    user = row.admin_user
    if user is None or not user.is_active or not user.password_hash:
        return None
    if user.password_updated_at is not None and row.created_at < user.password_updated_at:
        return None

    if row.last_seen_at is None or now - row.last_seen_at >= _LAST_SEEN_WRITE_INTERVAL:
        row.last_seen_at = now
        db.commit()

    return row, user


def revoke_session(db: Session, session_db_id: int) -> None:
    """Revokes one session (logout). Caller commits."""
    db.execute(
        update(models.AdminSession)
        .where(models.AdminSession.id == session_db_id, models.AdminSession.revoked_at.is_(None))
        .values(revoked_at=utcnow())
        .execution_options(synchronize_session=False)
    )


def revoke_all_sessions(db: Session, admin_user_id: int) -> int:
    """Revokes every still-active session for a user (logout-all,
    password change/reset). Caller commits. Returns how many were revoked."""
    result = db.execute(
        update(models.AdminSession)
        .where(
            models.AdminSession.admin_user_id == admin_user_id,
            models.AdminSession.revoked_at.is_(None),
        )
        .values(revoked_at=utcnow())
        .execution_options(synchronize_session=False)
    )
    return result.rowcount


def new_csrf_token() -> str:
    return secrets.token_urlsafe(32)


def set_auth_cookies(response: Response, session_cookie_value: str, csrf_token: str) -> None:
    """Issues the session and CSRF cookies together. Neither has a Domain
    attribute (required by the __Host- prefix), so both are host-only to
    the API host that set them."""
    response.set_cookie(
        SESSION_COOKIE_NAME,
        session_cookie_value,
        max_age=SESSION_MAX_AGE_SECONDS,
        path="/",
        secure=True,
        httponly=True,
        samesite="lax",
    )
    response.set_cookie(
        CSRF_COOKIE_NAME,
        csrf_token,
        max_age=SESSION_MAX_AGE_SECONDS,
        path="/",
        secure=True,
        httponly=False,
        samesite="lax",
    )


def mark_no_store(response: Response) -> None:
    """For responses whose BODY carries the CSRF token (login,
    activation, GET /auth/csrf): no browser, proxy or CDN may store them,
    so the token can never be replayed from a cache or back/forward
    history. Pragma covers legacy HTTP/1.0 caches."""
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"


def clear_auth_cookies(response: Response) -> None:
    response.delete_cookie(SESSION_COOKIE_NAME, path="/", secure=True, httponly=True, samesite="lax")
    response.delete_cookie(CSRF_COOKIE_NAME, path="/", secure=True, httponly=False, samesite="lax")


# --- Stale auth-record pruning (Hardening Batch 2, B2-6) ---
# Revoked/expired sessions and spent reset tokens can never authenticate
# again; they are kept for AUTH_RECORD_RETENTION (incident investigation,
# alongside the audit trail) and then deleted so the tables stay small.
AUTH_RECORD_RETENTION = timedelta(days=30)


def prune_stale_auth_records(now=None, session_factory=None) -> dict:
    """Deletes sessions revoked or expired more than AUTH_RECORD_RETENTION
    ago, expired trusted devices, and password-reset tokens that expired
    more than AUTH_RECORD_RETENTION ago. Only rows that can no longer
    authenticate are ever touched. Returns the counts deleted."""
    from sqlalchemy import delete, or_

    from .database import SessionLocal

    now = now or utcnow()
    cutoff = now - AUTH_RECORD_RETENTION
    db = (session_factory or SessionLocal)()
    try:
        sessions = db.execute(
            delete(models.AdminSession)
            .where(or_(models.AdminSession.expires_at < cutoff, models.AdminSession.revoked_at < cutoff))
            .execution_options(synchronize_session=False)
        ).rowcount
        devices = db.execute(
            delete(models.TrustedDevice)
            .where(models.TrustedDevice.expires_at < now)
            .execution_options(synchronize_session=False)
        ).rowcount
        reset_tokens = db.execute(
            delete(models.PasswordResetToken)
            .where(models.PasswordResetToken.expires_at < cutoff)
            .execution_options(synchronize_session=False)
        ).rowcount
        db.commit()
    finally:
        db.close()
    result = {"sessions": sessions, "trusted_devices": devices, "password_reset_tokens": reset_tokens}
    if any(result.values()):
        logger.info("Pruned stale auth records %s", result)
    return result
