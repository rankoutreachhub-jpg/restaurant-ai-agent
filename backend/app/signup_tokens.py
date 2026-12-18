"""
Single-use, expiring bearer tokens for email verification, account
activation, and password reset (Phase 1).

Shape: a plain high-entropy random value (secrets.token_urlsafe(32),
~256 bits). Only sha256(token) is ever stored — the same "never store
the plaintext" rule app/admin_keys.py applies to API keys, and for the
same reason sha256 (not a slow KDF) is correct here: the input is a
random secret this backend generates, not a guessable human choice.

Lookup is by sha256(presented token) against a unique/indexed column —
an equality lookup, not a loop comparing one secret against many, so it
leaks nothing useful by timing.

No signing secret / environment variable is needed: unlike a stateless
signed token, these are only meaningful together with their database
row, which is also what makes them single-use. Consumption is ALWAYS a
single conditional UPDATE (see atomic_consume) — never read-then-write —
so two concurrent requests presenting the same valid token cannot both
succeed: exactly one observes row count 1.

Raw tokens are never logged, never stored, never sent to Sentry (see
app/monitoring.py's scrubbing), and never travel in a backend URL: the
email link points at a frontend page, which POSTs the token in a JSON
body (see app/routers/signup.py and frontend/activate.html).
"""

import hashlib
import secrets
from datetime import datetime, timedelta
from typing import Optional

from sqlalchemy import update
from sqlalchemy.orm import Session

EMAIL_VERIFICATION_TTL = timedelta(hours=24)

# The activation token is generated ONCE, when the activation email is
# queued, and reused unchanged by every retry/resend of that same
# logical email (required for Resend idempotency — see
# app/account_provisioning.py). 72h comfortably covers the outbox's full
# retry schedule (~5h21m) plus time for the owner to actually open it.
ACTIVATION_TTL = timedelta(hours=72)

PASSWORD_RESET_TTL = timedelta(minutes=30)

_MIN_TOKEN_LENGTH = 20
_MAX_TOKEN_LENGTH = 200


def utcnow() -> datetime:
    """Naive UTC, matching every other DateTime column in this codebase
    (they are all written with datetime.utcnow)."""
    return datetime.utcnow()


def generate_token() -> tuple[str, str]:
    """Returns (plaintext_token, token_hash). The plaintext goes into an
    email link exactly once; only the hash is persisted."""
    token = secrets.token_urlsafe(32)
    return token, hash_token(token)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def normalize_presented_token(token: object) -> Optional[str]:
    """Cheap shape check before any database work. None means "cannot
    possibly be a token we issued" — callers treat it exactly like an
    unknown/expired token (same generic response)."""
    if not isinstance(token, str):
        return None
    token = token.strip()
    if not (_MIN_TOKEN_LENGTH <= len(token) <= _MAX_TOKEN_LENGTH):
        return None
    if not all(c.isalnum() or c in "-_" for c in token):
        return None
    return token


def atomic_consume(db: Session, model, row_id: int, consumed_column: str, *conditions) -> bool:
    """
    Sets `consumed_column` to now on exactly one row, if and only if it
    is still NULL and every extra SQL condition still holds (typically
    "not expired"). Returns True only for the request whose UPDATE
    actually changed the row. Does not commit — the caller commits this
    together with whatever the consumption authorizes, so either both
    happen or neither does.
    """
    column = getattr(model, consumed_column)
    result = db.execute(
        update(model)
        .where(model.id == row_id, column.is_(None), *conditions)
        .values({consumed_column: utcnow()})
        .execution_options(synchronize_session=False)
    )
    return result.rowcount == 1
