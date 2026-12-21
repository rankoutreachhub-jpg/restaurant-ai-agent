"""
Hardening Batch 2, B2-6 — session lifecycle.

  - Change password: needs a signed-in session, CSRF and the CURRENT
    password (wrong guesses hit the sign-in failure limits); on success
    every other session and every trusted device is revoked and this
    browser gets a fresh session.
  - Users can list and revoke only their OWN sessions.
  - Revoked/expired sessions, expired devices and old reset tokens are
    pruned after the retention period; live ones are never touched.
"""

import uuid
from contextlib import contextmanager
from datetime import timedelta

from fastapi.testclient import TestClient

from app import models
from app.main import app
from app.sessions import AUTH_RECORD_RETENTION, SESSION_COOKIE_NAME, prune_stale_auth_records
from app.signup_tokens import utcnow
from phase1_support import ORIGIN, create_password_user, unique_email

PASSWORD = "a-long-enough-password-123"
NEW_PASSWORD = "an-even-longer-new-password-456"


@contextmanager
def browser(ip="198.51.100.20"):
    with TestClient(app, base_url="https://testserver", client=(ip, 50000)) as c:
        yield c


def _sign_in(c, email, password=PASSWORD):
    r = c.post("/auth/login", json={"email": email, "password": password}, headers={"Origin": ORIGIN})
    assert r.status_code == 200, r.text
    return r.json()["csrf_token"]


def _write(c, path, csrf, body=None):
    return c.post(path, json=body or {}, headers={"Origin": ORIGIN, "X-CSRF-Token": csrf})


def _user(db, email):
    db.expire_all()
    return db.query(models.AdminUser).filter_by(email=email).one()


def _new_user(db):
    email = unique_email("owner")
    create_password_user(db, email, PASSWORD)
    return email


# --- Change password ---

def test_change_password_revokes_every_other_session_and_device(db):
    email = _new_user(db)
    with browser() as a, browser("198.51.100.21") as b:
        csrf_a = _sign_in(a, email)
        _sign_in(b, email)
        old_a_cookie = a.cookies.get(SESSION_COOKIE_NAME)
        r = _write(a, "/auth/change-password", csrf_a,
                   {"current_password": PASSWORD, "new_password": NEW_PASSWORD})
        assert r.status_code == 200, r.text
        assert r.json()["csrf_token"] != csrf_a
        assert r.headers["Cache-Control"].startswith("no-store")
        assert a.cookies.get(SESSION_COOKIE_NAME) != old_a_cookie
        assert a.get("/admin/me").status_code == 200      # this browser: fresh session
        assert b.get("/admin/me").status_code == 401      # every other session: gone
    with browser() as stale:
        stale.cookies.set(SESSION_COOKIE_NAME, old_a_cookie)
        assert stale.get("/admin/me").status_code == 401  # the pre-change cookie of this browser too
    user = _user(db, email)
    assert db.query(models.TrustedDevice).filter_by(admin_user_id=user.id).count() == 1  # only the new one
    assert db.query(models.AuditEvent).filter_by(action="auth.password_changed", actor_admin_user_id=user.id).count() == 1
    with browser() as c:
        assert c.post("/auth/login", json={"email": email, "password": PASSWORD},
                      headers={"Origin": ORIGIN}).status_code == 401
        assert _sign_in(c, email, NEW_PASSWORD)


def test_wrong_current_password_is_refused_and_limited(db):
    email = _new_user(db)
    with browser() as a:
        csrf = _sign_in(a, email)
        a.cookies.delete("__Host-device")                  # an untrusted browser holding the session
        statuses = [_write(a, "/auth/change-password", csrf,
                           {"current_password": f"guess-{i}-xxxxxxxx", "new_password": NEW_PASSWORD}).status_code
                    for i in range(11)]
    assert statuses[:10] == [400] * 10 and statuses[10] == 429
    assert db.query(models.AuditEvent).filter_by(action="auth.password_change_failed").count() >= 10
    # (That address is now limited for sign-ins too — the guessing limits
    # are shared with the login form; check from another address.)
    with browser("203.0.113.99") as c:
        assert _sign_in(c, email)                          # password unchanged


def test_change_password_requires_csrf(db):
    email = _new_user(db)
    with browser() as a:
        _sign_in(a, email)
        r = a.post("/auth/change-password", json={"current_password": PASSWORD, "new_password": NEW_PASSWORD},
                   headers={"Origin": ORIGIN})
        assert r.status_code == 403


def test_change_password_rejects_api_keys(scoped_admin_key, second_restaurant):
    _, headers = scoped_admin_key([second_restaurant])
    with browser() as c:
        r = c.post("/auth/change-password", json={"current_password": "x", "new_password": NEW_PASSWORD},
                   headers=headers)
        assert r.status_code == 400


def test_change_password_policy(db):
    email = _new_user(db)
    with browser() as a:
        csrf = _sign_in(a, email)
        assert _write(a, "/auth/change-password", csrf,
                      {"current_password": PASSWORD, "new_password": "short"}).status_code == 422
        assert _write(a, "/auth/change-password", csrf,
                      {"current_password": PASSWORD, "new_password": PASSWORD}).status_code == 422
        assert a.get("/admin/me").status_code == 200       # nothing revoked by a refused change


# --- Own sessions only ---

def test_list_shows_only_own_active_sessions_without_secrets(db):
    email, other = _new_user(db), _new_user(db)
    with browser() as a, browser("198.51.100.22") as b, browser("198.51.100.23") as o:
        _sign_in(a, email)
        _sign_in(b, email)
        _sign_in(o, other)
        r = a.get("/auth/sessions")
        assert r.status_code == 200 and r.headers["Cache-Control"].startswith("no-store")
        sessions = r.json()["sessions"]
        assert len(sessions) == 2 and sum(s["current"] for s in sessions) == 1
        assert set(sessions[0]) == {"id", "created_at", "last_seen_at", "expires_at", "user_agent", "current"}
        assert "sess_" not in r.text and a.cookies.get(SESSION_COOKIE_NAME).split(".")[1] not in r.text
        other_ids = {s["id"] for s in o.get("/auth/sessions").json()["sessions"]}
        assert not other_ids & {s["id"] for s in sessions}


def test_revoke_own_other_session(db):
    email = _new_user(db)
    with browser() as a, browser("198.51.100.24") as b:
        csrf = _sign_in(a, email)
        _sign_in(b, email)
        other = next(s for s in a.get("/auth/sessions").json()["sessions"] if not s["current"])
        assert _write(a, f"/auth/sessions/{other['id']}/revoke", csrf).status_code == 200
        assert b.get("/admin/me").status_code == 401
        assert a.get("/admin/me").status_code == 200
        user = _user(db, email)
        assert db.query(models.AuditEvent).filter_by(action="auth.session_revoked", actor_admin_user_id=user.id).count() == 1


def test_revoking_the_current_session_signs_out(db):
    email = _new_user(db)
    with browser() as a:
        csrf = _sign_in(a, email)
        current = next(s for s in a.get("/auth/sessions").json()["sessions"] if s["current"])
        r = _write(a, f"/auth/sessions/{current['id']}/revoke", csrf)
        assert r.status_code == 200 and SESSION_COOKIE_NAME in r.headers.get("set-cookie", "")
        assert a.get("/admin/me").status_code == 401


def test_cannot_revoke_another_users_session(db):
    email, victim = _new_user(db), _new_user(db)
    with browser() as attacker, browser("198.51.100.25") as v:
        csrf = _sign_in(attacker, email)
        _sign_in(v, victim)
        victim_id = v.get("/auth/sessions").json()["sessions"][0]["id"]
        assert _write(attacker, f"/auth/sessions/{victim_id}/revoke", csrf).status_code == 404
        assert _write(attacker, "/auth/sessions/999999999/revoke", csrf).status_code == 404
        assert v.get("/admin/me").status_code == 200       # untouched


def test_revoke_requires_csrf(db):
    email = _new_user(db)
    with browser() as a, browser("198.51.100.26") as b:
        _sign_in(a, email)
        _sign_in(b, email)
        other = next(s for s in a.get("/auth/sessions").json()["sessions"] if not s["current"])
        assert a.post(f"/auth/sessions/{other['id']}/revoke", headers={"Origin": ORIGIN}).status_code == 403
        assert b.get("/admin/me").status_code == 200


# --- Pruning ---

def test_pruning_deletes_only_records_that_can_no_longer_authenticate(db):
    email = _new_user(db)
    with browser() as a:
        _sign_in(a, email)
        user = _user(db, email)
        now = utcnow()
        old = now - AUTH_RECORD_RETENTION - timedelta(days=1)
        recent = now - timedelta(days=1)

        def session(**kw):
            row = models.AdminSession(session_id=f"sess_{uuid.uuid4().hex}", session_secret_hash="h",
                                      admin_user_id=user.id, created_at=old, expires_at=now + timedelta(hours=1), **kw)
            db.add(row)
            return row

        expired_long_ago = session()
        expired_long_ago.expires_at = old
        revoked_long_ago = session(revoked_at=old)
        revoked_recently = session(revoked_at=recent)
        db.add_all([
            models.TrustedDevice(admin_user_id=user.id, device_hash="expired-device", expires_at=recent),
            models.TrustedDevice(admin_user_id=user.id, device_hash="valid-device", expires_at=now + timedelta(days=5)),
            models.PasswordResetToken(admin_user_id=user.id, token_hash="old-reset", expires_at=old),
            models.PasswordResetToken(admin_user_id=user.id, token_hash="recent-reset", expires_at=recent),
        ])
        db.commit()
        ids = {expired_long_ago.id, revoked_long_ago.id, revoked_recently.id}

        result = prune_stale_auth_records(now=now)

        db.expire_all()
        remaining = {r.id for r in db.query(models.AdminSession).filter(models.AdminSession.id.in_(ids))}
        assert remaining == {revoked_recently.id}
        assert result["sessions"] >= 2
        hashes = {d.device_hash for d in db.query(models.TrustedDevice).filter_by(admin_user_id=user.id)}
        assert "expired-device" not in hashes and "valid-device" in hashes
        tokens = {t.token_hash for t in db.query(models.PasswordResetToken).filter_by(admin_user_id=user.id)}
        assert tokens == {"recent-reset"}
        assert a.get("/admin/me").status_code == 200       # the live session is untouched
