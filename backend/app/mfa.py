"""
Mandatory MFA for platform administrators (Receptionist Task 19).

Who: every AdminUser with a platform role (super admin, platform support).
Their password alone never grants platform privileges: app/auth.py resolves
a session that hasn't passed MFA to an identity with NO privileges
(mfa_pending), which can only enroll or verify here. Restaurant users are
unaffected.

Second factor: TOTP (RFC 6238 — HMAC-SHA1, 6 digits, 30 s steps, ±1 step
tolerance), compatible with any authenticator app. Implemented on the
standard library and checked against the RFC's own test vectors.

Secrets at rest: the TOTP secret is stored only encrypted with AES-256-GCM
(the `cryptography` package), the key derived (HKDF-SHA256) from
MFA_ENCRYPTION_KEY, with the admin user id as associated data so a row's
ciphertext can't be moved to another user. MFA_ENCRYPTION_KEY_PREVIOUS
decrypts during a key rotation (re-encrypted on next use).

Replay: a code is accepted only if its time step is later than the last
accepted one, with an atomic UPDATE ... WHERE last_used_step < step, so two
simultaneous requests with the same code can't both succeed.

Guessing: failures are counted per user in the database (durable across
processes and restarts); MAX_FAILURES within the lock window locks MFA
for LOCK_DURATION. A per-IP rate limiter applies as well (app/rate_limit.py).

Recovery codes: RECOVERY_CODE_COUNT random codes, shown once, stored only as
sha256 hashes; each is consumed with an atomic UPDATE ... WHERE used_at IS
NULL, so a code works exactly once even under concurrency.

Session elevation: passing MFA issues a NEW session (and CSRF token) marked
mfa_verified_at and revokes the pending one (no session fixation). A session
pending MFA expires after PENDING_SESSION_LIFETIME.

Recovery without a bypass: losing both the authenticator and all recovery
codes is fixed only by ANOTHER MFA-verified super admin (POST
/admin/platform/admin-users/{id}/reset-mfa, audit-recorded), which revokes
the user's sessions and makes them enroll again after signing in with their
password. For the very last super admin, an operator with direct database
access runs backend/ops/platform_admin.py reset-mfa (same effect, recorded).
"""

import base64
import hashlib
import hmac
import secrets
import struct
import time
from datetime import datetime, timedelta, timezone
from typing import Optional
from urllib.parse import quote

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from sqlalchemy import update
from sqlalchemy.orm import Session

from . import config, models
from .roles import PLATFORM_ROLES

ISSUER = "Jantar AI"
STEP_SECONDS = 30
DIGITS = 6
WINDOW_STEPS = 1
SECRET_BYTES = 20
MAX_FAILURES = 5
LOCK_DURATION = timedelta(minutes=15)
RECOVERY_CODE_COUNT = 10
PENDING_SESSION_LIFETIME = timedelta(minutes=10)
_CIPHER_VERSION = "v1"


class MfaError(Exception):
    """A refusal with a message that is safe to show (never a secret)."""

    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def mfa_required(user: models.AdminUser) -> bool:
    return user.platform_role in PLATFORM_ROLES


# --- TOTP (RFC 6238) ------------------------------------------------------------------

def new_secret() -> str:
    return base64.b32encode(secrets.token_bytes(SECRET_BYTES)).decode().rstrip("=")


def _key_bytes(secret_b32: str) -> bytes:
    return base64.b32decode(secret_b32 + "=" * (-len(secret_b32) % 8), casefold=True)


def totp_at(secret_b32: str, step: int, *, digits: int = DIGITS, digest=hashlib.sha1) -> str:
    mac = hmac.new(_key_bytes(secret_b32), struct.pack(">Q", step), digest).digest()
    offset = mac[-1] & 0x0F
    value = (struct.unpack(">I", mac[offset:offset + 4])[0] & 0x7FFFFFFF) % (10 ** digits)
    return str(value).zfill(digits)


def current_step(now: Optional[float] = None) -> int:
    return int((time.time() if now is None else now) // STEP_SECONDS)


def matching_step(secret_b32: str, code: str, now: Optional[float] = None) -> Optional[int]:
    """The time step `code` belongs to within the tolerance window, else None.
    Constant-time comparison for every candidate."""
    code = "".join(ch for ch in str(code or "") if ch.isdigit())
    if len(code) != DIGITS:
        return None
    step = current_step(now)
    found = None
    for candidate in range(step - WINDOW_STEPS, step + WINDOW_STEPS + 1):
        if hmac.compare_digest(totp_at(secret_b32, candidate), code):
            found = candidate
    return found


def provisioning_uri(secret_b32: str, account: str) -> str:
    label = quote(f"{ISSUER}:{account}")
    return (f"otpauth://totp/{label}?secret={secret_b32}&issuer={quote(ISSUER)}"
            f"&algorithm=SHA1&digits={DIGITS}&period={STEP_SECONDS}")


# --- Encryption at rest -----------------------------------------------------------------

def _derive(material: str) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=b"jantar-ai-mfa-v1",
                info=b"totp-secret-encryption").derive(material.encode("utf-8"))


def _keys() -> list:
    keys = []
    if config.MFA_ENCRYPTION_KEY:
        keys.append(_derive(config.MFA_ENCRYPTION_KEY))
    elif not config.IS_DEPLOYED_ENV:
        keys.append(_derive("development-only:" + config.ADMIN_API_KEY))   # never in staging/production
    if config.MFA_ENCRYPTION_KEY_PREVIOUS:
        keys.append(_derive(config.MFA_ENCRYPTION_KEY_PREVIOUS))
    if not keys:
        raise MfaError("MFA is not configured on this server.", 503)
    return keys


def encrypt_secret(secret_b32: str, admin_user_id: int) -> str:
    nonce = secrets.token_bytes(12)
    ct = AESGCM(_keys()[0]).encrypt(nonce, secret_b32.encode(), f"admin_mfa:{admin_user_id}".encode())
    return f"{_CIPHER_VERSION}:" + base64.urlsafe_b64encode(nonce + ct).decode()


def decrypt_secret(ciphertext: str, admin_user_id: int) -> tuple:
    """(secret, needs_reencryption). Raises MfaError if no key can open it."""
    version, _, body = ciphertext.partition(":")
    if version != _CIPHER_VERSION:
        raise MfaError("Unreadable authenticator record.", 500)
    raw = base64.urlsafe_b64decode(body.encode())
    nonce, ct = raw[:12], raw[12:]
    for index, key in enumerate(_keys()):
        try:
            secret = AESGCM(key).decrypt(nonce, ct, f"admin_mfa:{admin_user_id}".encode()).decode()
            return secret, index > 0
        except InvalidTag:
            continue
    raise MfaError("This authenticator can't be read with the configured key. Ask another super admin to "
                   "reset your MFA.", 500)


# --- Recovery codes ---------------------------------------------------------------------

def _normalize_code(code: str) -> str:
    return "".join(ch for ch in str(code or "").lower() if ch.isalnum())


def hash_recovery_code(code: str) -> str:
    return hashlib.sha256(("jantar-recovery:" + _normalize_code(code)).encode()).hexdigest()


def new_recovery_codes(db: Session, admin_user_id: int) -> list:
    """Replaces every recovery code of this user; returns the plaintext codes
    (shown once, never stored). Caller commits."""
    alphabet = "abcdefghjkmnpqrstuvwxyz23456789"
    codes = ["-".join("".join(secrets.choice(alphabet) for _ in range(4)) for _ in range(3))
             for _ in range(RECOVERY_CODE_COUNT)]
    db.query(models.AdminMfaRecoveryCode).filter_by(admin_user_id=admin_user_id).delete(synchronize_session=False)
    now = utcnow()
    db.add_all(models.AdminMfaRecoveryCode(admin_user_id=admin_user_id, code_hash=hash_recovery_code(c),
                                           created_at=now) for c in codes)
    return codes


def recovery_codes_remaining(db: Session, admin_user_id: int) -> int:
    return db.query(models.AdminMfaRecoveryCode).filter_by(admin_user_id=admin_user_id, used_at=None).count()


def _consume_recovery_code(db: Session, admin_user_id: int, code: str) -> bool:
    result = db.execute(
        update(models.AdminMfaRecoveryCode)
        .where(models.AdminMfaRecoveryCode.admin_user_id == admin_user_id,
               models.AdminMfaRecoveryCode.code_hash == hash_recovery_code(code),
               models.AdminMfaRecoveryCode.used_at.is_(None))
        .values(used_at=utcnow()).execution_options(synchronize_session=False))
    return result.rowcount == 1


# --- Authenticator state ------------------------------------------------------------------

def authenticator(db: Session, admin_user_id: int) -> Optional[models.AdminMfa]:
    return db.get(models.AdminMfa, admin_user_id)


def is_enrolled(db: Session, admin_user_id: int) -> bool:
    row = authenticator(db, admin_user_id)
    return bool(row and row.enabled_at)


def start_enrollment(db: Session, user: models.AdminUser) -> dict:
    """A fresh secret for a user who isn't enrolled yet (repeatable until
    confirmed). Caller commits."""
    row = authenticator(db, user.id)
    if row is not None and row.enabled_at is not None:
        raise MfaError("MFA is already set up for this account.", 409)
    secret = new_secret()
    now = utcnow()
    if row is None:
        row = models.AdminMfa(admin_user_id=user.id, created_at=now)
        db.add(row)
    row.secret_ciphertext = encrypt_secret(secret, user.id)
    row.last_used_step, row.failed_attempts, row.locked_until, row.updated_at = None, 0, None, now
    return {"secret": secret, "otpauth_uri": provisioning_uri(secret, user.email or user.label)}


def _check_lock(row: models.AdminMfa) -> None:
    if row.locked_until and row.locked_until > utcnow():
        raise MfaError("Too many incorrect codes. MFA is locked for a few minutes; try again later.", 429)


def _record_failure(db: Session, row: models.AdminMfa) -> None:
    row.failed_attempts = (row.failed_attempts or 0) + 1
    if row.failed_attempts >= MAX_FAILURES:
        row.locked_until = utcnow() + LOCK_DURATION
        row.failed_attempts = 0
    row.updated_at = utcnow()
    db.commit()


def _accept_step(db: Session, row: models.AdminMfa, step: int) -> bool:
    result = db.execute(
        update(models.AdminMfa)
        .where(models.AdminMfa.admin_user_id == row.admin_user_id,
               (models.AdminMfa.last_used_step.is_(None)) | (models.AdminMfa.last_used_step < step))
        .values(last_used_step=step, failed_attempts=0, locked_until=None, updated_at=utcnow())
        .execution_options(synchronize_session=False))
    return result.rowcount == 1


def confirm_enrollment(db: Session, user: models.AdminUser, code: str, now: Optional[float] = None) -> list:
    """Enables MFA with a first valid code; returns new recovery codes.
    Caller commits."""
    row = authenticator(db, user.id)
    if row is None:
        raise MfaError("Start MFA setup first.", 409)
    if row.enabled_at is not None:
        raise MfaError("MFA is already set up for this account.", 409)
    _check_lock(row)
    secret, _ = decrypt_secret(row.secret_ciphertext, user.id)
    step = matching_step(secret, code, now)
    if step is None:
        _record_failure(db, row)
        raise MfaError("That code isn't right. Check the time on your device and try the newest code.", 401)
    if not _accept_step(db, row, step):
        raise MfaError("That code has already been used. Wait for the next one.", 401)
    row.enabled_at = utcnow()
    return new_recovery_codes(db, user.id)


def verify(db: Session, user: models.AdminUser, code: Optional[str] = None,
           recovery_code: Optional[str] = None, now: Optional[float] = None) -> str:
    """Checks a TOTP or a recovery code; returns "totp" or "recovery_code".
    Raises MfaError. Commits failure counters itself; caller commits success."""
    row = authenticator(db, user.id)
    if row is None or row.enabled_at is None:
        raise MfaError("MFA isn't set up for this account yet.", 409)
    _check_lock(row)
    if recovery_code:
        if _consume_recovery_code(db, user.id, recovery_code):
            row.failed_attempts, row.locked_until, row.updated_at = 0, None, utcnow()
            return "recovery_code"
        _record_failure(db, row)
        raise MfaError("That recovery code isn't valid or has already been used.", 401)
    secret, rotate = decrypt_secret(row.secret_ciphertext, user.id)
    step = matching_step(secret, code, now)
    if step is None:
        _record_failure(db, row)
        raise MfaError("That code isn't right. Try the newest code from your authenticator app.", 401)
    if not _accept_step(db, row, step):
        _record_failure(db, row)
        raise MfaError("That code has already been used. Wait for the next one.", 401)
    if rotate:
        row.secret_ciphertext = encrypt_secret(secret, user.id)
    return "totp"


def reset(db: Session, admin_user_id: int) -> None:
    """Removes the authenticator and recovery codes (the user enrolls again).
    Caller revokes sessions, records the audit event and commits."""
    db.query(models.AdminMfaRecoveryCode).filter_by(admin_user_id=admin_user_id).delete(synchronize_session=False)
    db.query(models.AdminMfa).filter_by(admin_user_id=admin_user_id).delete(synchronize_session=False)


def pending_session_expired(session_row: models.AdminSession) -> bool:
    return session_row.mfa_verified_at is None and session_row.created_at is not None and \
        utcnow() - session_row.created_at > PENDING_SESSION_LIFETIME
