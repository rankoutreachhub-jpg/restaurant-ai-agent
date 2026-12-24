"""
Receptionist Task 19 — mandatory MFA for platform admins, through the real
API: password + TOTP sign-in, enrollment, recovery codes, replay and reuse,
lockout and rate limits, CSRF, session rotation / expiry / revocation, the
static key in production, and safe recovery. Nothing here bypasses MFA: the
"enrolled" fixture users still have to present a real code.
"""

import json
import logging
import os
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import config, mfa, models
from app.database import SessionLocal
from app.main import app
from phase1_support import MFA_STATE, ORIGIN, create_password_user, login, mfa_code_for, unique_email

PASSWORD = "platform mfa passphrase"
BACKEND = Path(__file__).resolve().parent.parent


def _user(role="super_admin", enrolled=True, restaurant_roles=()):
    db = SessionLocal()
    email = unique_email(role)
    uid = create_password_user(db, email, PASSWORD, platform_role=role, mfa_enrolled=enrolled,
                               restaurant_roles=restaurant_roles)
    db.close()
    return email, uid


def _client():
    return TestClient(app, base_url="https://testserver")


def _password_only(c, email):
    r = login(c, email, PASSWORD, complete_mfa_step=False)
    assert r.status_code == 200, r.text
    return r.json()


def _post(c, path, body, csrf):
    return c.post(path, json=body, headers={"Origin": ORIGIN, "X-CSRF-Token": csrf})


def _session_cookie(c):
    return c.cookies.get("__Host-session")


# --- A password alone grants nothing ----------------------------------------------------

@pytest.mark.parametrize("role", ["super_admin", "support_admin"])
def test_a_password_alone_grants_no_platform_access(role, second_restaurant):
    email, _ = _user(role, restaurant_roles=[(second_restaurant, "owner")])
    with _client() as c:
        body = _password_only(c, email)
        assert body["mfa"] == "verify" and body["restaurant_access"] == [] and body["restaurant_ids"] == []
        me = c.get("/admin/me").json()
        assert me["mfa_pending"] is True and me["is_superadmin"] is False and me["platform_role"] is None
        assert c.get("/admin/platform/restaurants").status_code == 403
        assert c.get("/admin/platform/admin-users").status_code == 403
        assert c.get(f"/admin/restaurant/{second_restaurant}").status_code == 404     # not even its own grant
        assert _post(c, "/auth/change-password", {"current_password": PASSWORD, "new_password": "x" * 20},
                     body["csrf_token"]).status_code == 403


def test_the_full_sign_in_with_a_code_grants_platform_access():
    email, _ = _user()
    with _client() as c:
        first = _password_only(c, email)
        pending_cookie = _session_cookie(c)
        r = _post(c, "/auth/mfa/verify", mfa_code_for(email), first["csrf_token"])
        assert r.status_code == 200 and r.json()["mfa"] == "verified" and r.json()["platform_role"] == "super_admin"
        assert _session_cookie(c) != pending_cookie and r.json()["csrf_token"] != first["csrf_token"]
        assert c.get("/admin/platform/restaurants").status_code == 200
        assert c.get("/admin/me").json()["mfa_pending"] is False
    with _client() as old:                                             # the pending session was revoked
        old.cookies.set("__Host-session", pending_cookie)
        assert old.get("/admin/me").status_code == 401


# --- Enrollment from scratch --------------------------------------------------------------

def test_enrollment_from_scratch_stores_only_encrypted_secret_and_hashed_codes(caplog):
    caplog.set_level(logging.DEBUG)
    email, uid = _user(enrolled=False)
    with _client() as c:
        body = _password_only(c, email)
        assert body["mfa"] == "enroll"
        assert _post(c, "/auth/mfa/verify", {"code": "123456"}, body["csrf_token"]).status_code == 409
        started = _post(c, "/auth/mfa/enroll/start", {}, body["csrf_token"]).json()
        secret = started["secret"]
        assert started["otpauth_uri"].startswith("otpauth://totp/Jantar%20AI%3A") and f"secret={secret}" in \
            started["otpauth_uri"]
        bad = _post(c, "/auth/mfa/enroll/confirm", {"code": "000000"}, body["csrf_token"])
        assert bad.status_code == 401 and c.get("/admin/platform/restaurants").status_code == 403
        done = _post(c, "/auth/mfa/enroll/confirm", {"code": mfa.totp_at(secret, mfa.current_step())},
                     body["csrf_token"])
        assert done.status_code == 200, done.text
        codes = done.json()["recovery_codes"]
        assert len(codes) == mfa.RECOVERY_CODE_COUNT == len(set(codes))
        assert c.get("/admin/platform/restaurants").status_code == 200                # elevated immediately
        assert _post(c, "/auth/mfa/enroll/start", {}, done.json()["csrf_token"]).status_code == 409
    db = SessionLocal()
    try:
        row = db.get(models.AdminMfa, uid)
        assert secret not in row.secret_ciphertext and row.secret_ciphertext.startswith("v1:")
        assert mfa.decrypt_secret(row.secret_ciphertext, uid)[0] == secret
        stored = [r.code_hash for r in db.query(models.AdminMfaRecoveryCode).filter_by(admin_user_id=uid)]
        assert len(stored) == 10 and not any(code in "".join(stored) for code in codes)
        assert stored[0] == mfa.hash_recovery_code(codes[0]) or mfa.hash_recovery_code(codes[0]) in stored
        audit = " ".join(a.details or "" for a in db.query(models.AuditEvent).filter_by(actor_admin_user_id=uid))
    finally:
        db.close()
    everything = caplog.text + audit
    assert secret not in everything and not any(code in everything for code in codes)


def test_a_secret_bound_to_one_user_cant_be_used_for_another():
    email_a, uid_a = _user(enrolled=False)
    _, uid_b = _user(enrolled=False)
    cipher = mfa.encrypt_secret(mfa.new_secret(), uid_a)
    with pytest.raises(mfa.MfaError):
        mfa.decrypt_secret(cipher, uid_b)


# --- Replay, reuse, lockout, rate limit, CSRF --------------------------------------------------

def test_a_code_can_be_used_only_once():
    email, _ = _user()
    code = mfa.totp_at(MFA_STATE[email]["secret"], mfa.current_step())
    with _client() as first:
        csrf = _password_only(first, email)["csrf_token"]
        assert _post(first, "/auth/mfa/verify", {"code": code}, csrf).status_code == 200
    with _client() as second:
        csrf = _password_only(second, email)["csrf_token"]
        replay = _post(second, "/auth/mfa/verify", {"code": code}, csrf)
        assert replay.status_code == 401 and "already been used" in replay.text
        assert second.get("/admin/platform/restaurants").status_code == 403


def test_simultaneous_use_of_one_code_succeeds_once():
    email, uid = _user()
    code = mfa.totp_at(MFA_STATE[email]["secret"], mfa.current_step())
    a, b = SessionLocal(), SessionLocal()
    try:
        user_a, user_b = a.get(models.AdminUser, uid), b.get(models.AdminUser, uid)
        assert mfa.verify(a, user_a, code=code) == "totp"
        a.commit()
        with pytest.raises(mfa.MfaError, match="already been used"):
            mfa.verify(b, user_b, code=code)
    finally:
        a.close()
        b.close()


def test_recovery_codes_work_exactly_once_and_only_for_their_owner():
    email, uid = _user()
    other, _ = _user()
    code = MFA_STATE[email]["recovery_codes"].pop()
    with _client() as c:
        csrf = _password_only(c, other)["csrf_token"]
        assert _post(c, "/auth/mfa/verify", {"recovery_code": code}, csrf).status_code == 401   # not theirs
    with _client() as c:
        csrf = _password_only(c, email)["csrf_token"]
        r = _post(c, "/auth/mfa/verify", {"recovery_code": code.upper().replace("-", " ")}, csrf)
        assert r.status_code == 200
    with _client() as c:
        csrf = _password_only(c, email)["csrf_token"]
        assert _post(c, "/auth/mfa/verify", {"recovery_code": code}, csrf).status_code == 401
    db = SessionLocal()
    assert mfa.recovery_codes_remaining(db, uid) == mfa.RECOVERY_CODE_COUNT - 1
    db.close()


def test_regenerating_recovery_codes_needs_a_verified_session_and_a_current_code():
    email, uid = _user()
    with _client() as c:
        pending = _password_only(c, email)["csrf_token"]
        assert _post(c, "/auth/mfa/recovery-codes", {"code": "123456"}, pending).status_code == 403
        csrf = _post(c, "/auth/mfa/verify", mfa_code_for(email), pending).json()["csrf_token"]
        assert _post(c, "/auth/mfa/recovery-codes", {"code": "000000"}, csrf).status_code == 401
        old_codes = list(MFA_STATE[email]["recovery_codes"])
        r = _post(c, "/auth/mfa/recovery-codes", mfa_code_for(email), csrf)
        assert r.status_code == 200 and len(r.json()["recovery_codes"]) == 10
    with _client() as c:
        csrf = _password_only(c, email)["csrf_token"]
        assert _post(c, "/auth/mfa/verify", {"recovery_code": old_codes[0]}, csrf).status_code == 401  # replaced


def test_repeated_wrong_codes_lock_mfa_even_against_the_right_code():
    email, uid = _user()
    with _client() as c:
        csrf = _password_only(c, email)["csrf_token"]
        for _ in range(mfa.MAX_FAILURES):
            assert _post(c, "/auth/mfa/verify", {"code": "000001"}, csrf).status_code == 401
        locked = _post(c, "/auth/mfa/verify", mfa_code_for(email), csrf)
        assert locked.status_code == 429 and c.get("/admin/platform/restaurants").status_code == 403
    db = SessionLocal()
    row = db.get(models.AdminMfa, uid)
    row.locked_until = mfa.utcnow() - timedelta(seconds=1)                 # the lock period has passed
    db.commit()
    db.close()
    with _client() as c:
        csrf = _password_only(c, email)["csrf_token"]
        assert _post(c, "/auth/mfa/verify", mfa_code_for(email), csrf).status_code == 200


def test_mfa_attempts_are_rate_limited_per_ip():
    email, _ = _user()
    with _client() as c:
        csrf = _password_only(c, email)["csrf_token"]
        statuses = [_post(c, "/auth/mfa/verify", {"code": "000002"}, csrf).status_code for _ in range(12)]
        assert 429 in statuses


@pytest.mark.parametrize("headers", [{}, {"X-CSRF-Token": "forged"}])
def test_mfa_verification_requires_the_csrf_token(headers):
    email, _ = _user()
    with _client() as c:
        _password_only(c, email)
        r = c.post("/auth/mfa/verify", json=mfa_code_for(email), headers={"Origin": ORIGIN, **headers})
        assert r.status_code == 403 and c.get("/admin/platform/restaurants").status_code == 403


def test_an_unfinished_mfa_sign_in_expires():
    email, _ = _user()
    with _client() as c:
        _password_only(c, email)
        db = SessionLocal()
        row = db.query(models.AdminSession).filter(models.AdminSession.mfa_verified_at.is_(None)).order_by(
            models.AdminSession.id.desc()).first()
        row.created_at = mfa.utcnow() - mfa.PENDING_SESSION_LIFETIME - timedelta(seconds=5)
        db.commit()
        db.close()
        assert c.get("/admin/me").status_code == 401


# --- Revocation, reset, recovery -------------------------------------------------------------------

def _verified_client(email):
    c = _client()
    c.__enter__()
    r = login(c, email, PASSWORD)
    assert r.status_code == 200 and r.json()["mfa"] == "verified", r.text
    c.headers["X-CSRF-Token"] = r.json()["csrf_token"]
    c.headers["Origin"] = ORIGIN
    return c


def test_super_admins_can_revoke_and_reset_others_but_never_themselves():
    boss_email, boss_id = _user()
    target_email, target_id = _user()
    boss, target = _verified_client(boss_email), _verified_client(target_email)
    try:
        assert target.get("/admin/platform/restaurants").status_code == 200
        r = boss.post(f"/admin/platform/admin-users/{target_id}/revoke-sessions")
        assert r.status_code == 200 and target.get("/admin/me").status_code == 401
        assert boss.post(f"/admin/platform/admin-users/{boss_id}/reset-mfa").status_code == 409
        assert boss.post(f"/admin/platform/admin-users/{target_id}/reset-mfa").status_code == 200
        with _client() as again:
            assert _password_only(again, target_email)["mfa"] == "enroll"            # must enroll again
        db = SessionLocal()
        actions = {a.action for a in db.query(models.AuditEvent).filter_by(actor_admin_user_id=boss_id)}
        db.close()
        assert {"platform.admin_sessions_revoked", "platform.admin_mfa_reset"} <= actions
    finally:
        boss.__exit__(None, None, None)
        target.__exit__(None, None, None)


def test_support_admins_and_restaurant_users_cant_reset_mfa(second_restaurant):
    support_email, _ = _user("support_admin")
    _, target_id = _user()
    support = _verified_client(support_email)
    try:
        assert support.post(f"/admin/platform/admin-users/{target_id}/reset-mfa").status_code == 403
        assert support.get("/admin/platform/restaurants").status_code == 200               # read-only still
    finally:
        support.__exit__(None, None, None)
    db = SessionLocal()
    owner_email = unique_email("mfa-owner")
    create_password_user(db, owner_email, PASSWORD, restaurant_roles=[(second_restaurant, "owner")])
    db.close()
    with _client() as c:
        body = _password_only(c, owner_email)
        assert body["mfa"] == "not_required" and c.get(f"/admin/restaurant/{second_restaurant}").status_code == 200
        assert _post(c, "/auth/mfa/enroll/start", {}, body["csrf_token"]).status_code == 403
        assert c.post(f"/admin/platform/admin-users/{target_id}/reset-mfa",
                      headers={"Origin": ORIGIN, "X-CSRF-Token": body["csrf_token"]}).status_code == 403


def test_a_password_reset_never_skips_mfa():
    email, uid = _user()
    db = SessionLocal()
    from app.password_hashing import hash_password
    user = db.get(models.AdminUser, uid)
    user.password_hash, user.password_updated_at = hash_password("a brand new passphrase"), mfa.utcnow()
    db.commit()
    db.close()
    with _client() as c:
        r = login(c, email, "a brand new passphrase", complete_mfa_step=False)
        assert r.json()["mfa"] == "verify" and c.get("/admin/platform/restaurants").status_code == 403


# --- The shared static key in staging / production ---------------------------------------------------

def test_the_static_key_grants_nothing_in_production_without_break_glass(client, monkeypatch, admin_headers):
    monkeypatch.setattr(config, "IS_DEPLOYED_ENV", True)
    monkeypatch.setattr(config, "STATIC_ADMIN_KEY_ALLOWED", False)
    assert client.get("/admin/platform/restaurants", headers=admin_headers).status_code == 401
    assert client.get("/admin/me", headers=admin_headers).status_code == 401


def test_break_glass_use_of_the_static_key_is_audit_recorded(client, monkeypatch, admin_headers, db):
    monkeypatch.setattr(config, "IS_DEPLOYED_ENV", True)
    monkeypatch.setattr(config, "STATIC_ADMIN_KEY_ALLOWED", True)
    before = db.query(models.AuditEvent).filter_by(action="auth.break_glass_key_used").count()
    assert client.get("/admin/platform/restaurants", headers=admin_headers).status_code == 200
    db.expire_all()
    assert db.query(models.AuditEvent).filter_by(action="auth.break_glass_key_used").count() == before + 1


def test_development_keeps_the_static_key(client, admin_headers):
    assert config.STATIC_ADMIN_KEY_ALLOWED is True
    assert client.get("/admin/platform/restaurants", headers=admin_headers).status_code == 200


# --- Encryption key rotation ------------------------------------------------------------------------------

def test_rotating_the_encryption_key_keeps_authenticators_working(monkeypatch):
    email, uid = _user()
    monkeypatch.setattr(config, "MFA_ENCRYPTION_KEY_PREVIOUS", config.MFA_ENCRYPTION_KEY or "")
    old_material = config.MFA_ENCRYPTION_KEY
    monkeypatch.setattr(config, "MFA_ENCRYPTION_KEY", "rotated-key-" + "r" * 40)
    if not old_material:                                     # development fallback key: make it the "previous"
        monkeypatch.setattr(config, "MFA_ENCRYPTION_KEY_PREVIOUS", "")
        db = SessionLocal()
        row = db.get(models.AdminMfa, uid)
        monkeypatch.setattr(config, "MFA_ENCRYPTION_KEY", "")
        secret = mfa.decrypt_secret(row.secret_ciphertext, uid)[0]
        monkeypatch.setattr(config, "MFA_ENCRYPTION_KEY", "old-key-" + "o" * 40)
        row.secret_ciphertext = mfa.encrypt_secret(secret, uid)
        db.commit()
        db.close()
        monkeypatch.setattr(config, "MFA_ENCRYPTION_KEY_PREVIOUS", "old-key-" + "o" * 40)
        monkeypatch.setattr(config, "MFA_ENCRYPTION_KEY", "rotated-key-" + "r" * 40)
    with _client() as c:
        csrf = _password_only(c, email)["csrf_token"]
        assert _post(c, "/auth/mfa/verify", mfa_code_for(email), csrf).status_code == 200
    db = SessionLocal()
    row = db.get(models.AdminMfa, uid)
    monkeypatch.setattr(config, "MFA_ENCRYPTION_KEY_PREVIOUS", "")
    assert mfa.decrypt_secret(row.secret_ciphertext, uid)[0] == MFA_STATE[email]["secret"]   # re-encrypted
    db.close()


def test_without_any_key_in_production_mfa_refuses_rather_than_guessing(monkeypatch):
    monkeypatch.setattr(config, "IS_DEPLOYED_ENV", True)
    monkeypatch.setattr(config, "MFA_ENCRYPTION_KEY", "")
    monkeypatch.setattr(config, "MFA_ENCRYPTION_KEY_PREVIOUS", "")
    with pytest.raises(mfa.MfaError, match="not configured"):
        mfa.encrypt_secret(mfa.new_secret(), 1)


# --- Operator tool ------------------------------------------------------------------------------------------

def _cli(*args, **env):
    full = dict(os.environ, **env)
    return subprocess.run([sys.executable, str(BACKEND / "ops" / "platform_admin.py"), *args], cwd=BACKEND,
                          env=full, capture_output=True, text=True, timeout=120)


def test_operator_tool_creates_lists_and_resets_without_printing_secrets():
    email = unique_email("cli-super")
    password = "cli bootstrap passphrase " + os.urandom(4).hex()
    created = _cli("create", "--email", email, "--password-env", "BOOT_PW", BOOT_PW=password)
    assert created.returncode == 0, created.stderr[-1500:]
    assert password not in created.stdout + created.stderr and json.loads(created.stdout)["platform_role"] == \
        "super_admin"
    with _client() as c:
        assert _password_only_with(c, email, password)["mfa"] == "enroll"
    listed = json.loads(_cli("list").stdout)
    assert any(r["email"] == email and r["mfa_enrolled"] is False for r in listed)
    assert _cli("create", "--email", email, "--password-env", "BOOT_PW", BOOT_PW="short").returncode != 0
    reset = _cli("reset-mfa", "--email", email)
    assert reset.returncode == 0 and json.loads(reset.stdout)["reset"]
    db = SessionLocal()
    assert db.query(models.AuditEvent).filter(models.AuditEvent.action.in_(
        ("operator.platform_admin_created", "operator.platform_admin_mfa_reset"))).count() >= 2
    db.close()


def _password_only_with(c, email, password):
    r = login(c, email, password, complete_mfa_step=False)
    assert r.status_code == 200, r.text
    return r.json()


def test_operator_tool_can_ask_for_the_password_without_echo(monkeypatch):
    import getpass
    import importlib.util
    spec = importlib.util.spec_from_file_location("platform_admin_cli", BACKEND / "ops" / "platform_admin.py")
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    answers = iter(["prompted passphrase 123", "prompted passphrase 123"])
    monkeypatch.setattr(getpass, "getpass", lambda prompt="": next(answers))
    email = unique_email("cli-prompt")
    assert cli.create(email, "super_admin")["platform_role"] == "super_admin"
    with _client() as c:
        assert _password_only_with(c, email, "prompted passphrase 123")["mfa"] == "enroll"
    mismatched = iter(["first passphrase 1234", "second passphrase 123"])
    monkeypatch.setattr(getpass, "getpass", lambda prompt="": next(mismatched))
    with pytest.raises(SystemExit, match="did not match"):
        cli.create(unique_email("cli-mismatch"), "super_admin")
