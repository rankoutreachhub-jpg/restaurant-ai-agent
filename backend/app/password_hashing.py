"""
Password hashing and password policy for human login identities
(Phase 1 — see app/models.py:AdminUser.password_hash).

Argon2id via argon2-cffi, using the library's own defaults (time_cost=3,
memory_cost=64 MiB, parallelism=4 — RFC 9106's recommended low-memory
profile). These parameters are encoded into every stored hash string, so
they can be raised later without invalidating existing hashes;
needs_rehash() tells the login path when a stored hash was made with
older parameters so it can be transparently upgraded on next login.

This is deliberately NOT app/admin_keys.py's sha256 scheme: that is only
safe because its input is a high-entropy secret this backend generates.
A human-chosen password needs a slow, memory-hard KDF to resist offline
guessing if the database is ever leaked.

Password policy (owner decision, aligned with NIST SP 800-63B): minimum
12 characters, no arbitrary composition rules. A maximum length is
enforced only as a denial-of-service guard on the hashing cost, far above
anything a real passphrase needs.
"""

from typing import Optional

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

MIN_PASSWORD_LENGTH = 12
MAX_PASSWORD_LENGTH = 256

_hasher = PasswordHasher()

# Verified against when a login names an email with no account, so an
# unknown email costs the same Argon2 work as a known one — otherwise the
# response time alone would reveal which emails have accounts. Computed
# once, lazily, from a value no user can ever have as their password.
_dummy_hash: Optional[str] = None


def password_policy_error(password: str) -> Optional[str]:
    """Returns a human-readable reason the password is unacceptable, or
    None if it satisfies the policy. Never echoes the password back."""
    if not isinstance(password, str):
        return "Password is required."
    if len(password) < MIN_PASSWORD_LENGTH:
        return f"Password must be at least {MIN_PASSWORD_LENGTH} characters long."
    if len(password) > MAX_PASSWORD_LENGTH:
        return f"Password must be at most {MAX_PASSWORD_LENGTH} characters long."
    if not password.strip():
        return "Password cannot be only whitespace."
    return None


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password: str, stored_hash: Optional[str]) -> bool:
    """Constant-work verification. False for a mismatch, a missing hash,
    or a malformed stored value — never raises for those cases."""
    if not stored_hash:
        burn_equivalent_verify_time()
        return False
    try:
        return _hasher.verify(stored_hash, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def needs_rehash(stored_hash: str) -> bool:
    try:
        return _hasher.check_needs_rehash(stored_hash)
    except InvalidHashError:
        return True


def burn_equivalent_verify_time() -> None:
    """Spends roughly one real verification's worth of Argon2 work, for
    code paths that must not be distinguishable by timing from a real
    password check (unknown email, account without a password)."""
    global _dummy_hash
    if _dummy_hash is None:
        _dummy_hash = _hasher.hash("jantar-dummy-password-never-valid")
    try:
        _hasher.verify(_dummy_hash, "not-the-dummy-password")
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        pass
