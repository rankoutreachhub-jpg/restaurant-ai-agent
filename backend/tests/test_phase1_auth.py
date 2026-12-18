"""
Phase 1 authentication: login, DB-backed revocable sessions, logout,
logout-all, password reset, CSRF, cookie attributes, rate limiting.
"""

from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app import models, password_hashing
from app.main import app
from app.sessions import CSRF_COOKIE_NAME, SESSION_COOKIE_NAME
from phase1_support import ORIGIN, FakeResend, configure_email, create_password_user, login, unique_email

PASSWORD = "a long and memorable passphrase"


@pytest.fixture()
def owner(db, second_restaurant):
    email = unique_email()
    user_id = create_password_user(db, email, PASSWORD, restaurant_roles=[(second_restaurant, "owner")])
    return {"email": email, "id": user_id, "restaurant_id": second_restaurant}


def _set_cookie_headers(response):
    return [v for k, v in response.headers.multi_items() if k.lower() == "set-cookie"]


def _csrf(client, response):
    return {"X-CSRF-Token": response.json()["csrf_token"]}


# --- Login ---

def test_valid_login_issues_hardened_cookies(https_client, owner):
    response = login(https_client, owner["email"], PASSWORD)
    assert response.status_code == 200
    cookies = _set_cookie_headers(response)
    session_cookie = next(c for c in cookies if c.startswith(SESSION_COOKIE_NAME + "="))
    csrf_cookie = next(c for c in cookies if c.startswith(CSRF_COOKIE_NAME + "="))
    for cookie in (session_cookie, csrf_cookie):
        lowered = cookie.lower()
        assert "secure" in lowered
        assert "samesite=lax" in lowered
        assert "path=/" in lowered
        assert "max-age=86400" in lowered
        assert "domain=" not in lowered
    assert "httponly" in session_cookie.lower()
    assert "httponly" not in csrf_cookie.lower()
    assert response.json()["csrf_token"] == csrf_cookie.split(";")[0].split("=", 1)[1]


def test_login_email_is_case_insensitive(https_client, owner):
    assert login(https_client, owner["email"].upper(), PASSWORD).status_code == 200


def test_wrong_password_and_unknown_email_get_identical_responses(https_client, owner):
    wrong = login(https_client, owner["email"], "definitely not the password")
    unknown = login(https_client, unique_email(), PASSWORD)
    assert wrong.status_code == unknown.status_code == 401
    assert wrong.json() == unknown.json() == {"detail": "Invalid email or password."}
    assert not _set_cookie_headers(wrong) and not _set_cookie_headers(unknown)


def test_unknown_email_still_spends_argon2_work(https_client, monkeypatch):
    calls = []
    original = password_hashing.burn_equivalent_verify_time
    monkeypatch.setattr("app.routers.auth_login.burn_equivalent_verify_time", lambda: calls.append(1) or original())
    login(https_client, unique_email(), PASSWORD)
    assert calls == [1]


def test_password_is_stored_as_argon2id_and_verifies(db, owner):
    user = db.query(models.AdminUser).filter_by(id=owner["id"]).one()
    assert user.password_hash.startswith("$argon2id$")
    assert password_hashing.verify_password(PASSWORD, user.password_hash)
    assert not password_hashing.verify_password(PASSWORD + "x", user.password_hash)


def test_password_policy():
    assert password_hashing.password_policy_error("x" * 11)
    assert password_hashing.password_policy_error(" " * 12)
    assert password_hashing.password_policy_error("x" * 257)
    assert password_hashing.password_policy_error("twelve chars") is None  # no composition rules


def test_session_row_stores_only_a_hash_of_the_secret(https_client, db, owner):
    response = login(https_client, owner["email"], PASSWORD)
    cookie_value = https_client.cookies.get(SESSION_COOKIE_NAME)
    session_id, secret = cookie_value.split(".", 1)
    db.expire_all()
    row = db.query(models.AdminSession).filter_by(session_id=session_id).one()
    assert secret not in row.session_secret_hash
    assert row.expires_at - row.created_at == timedelta(hours=24)
    assert response.json()["restaurant_ids"] == [owner["restaurant_id"]]


def test_deactivated_user_cannot_log_in_and_existing_session_stops(https_client, db, owner, admin_headers, client):
    login(https_client, owner["email"], PASSWORD)
    assert https_client.get("/admin/me").status_code == 200
    client.patch(f"/admin/platform/admin-users/{owner['id']}", json={"is_active": False}, headers=admin_headers)
    assert https_client.get("/admin/me").status_code == 401
    assert login(https_client, owner["email"], PASSWORD).status_code == 401


def test_login_is_rate_limited_per_email(https_client, owner):
    statuses = [login(https_client, owner["email"], "wrong password here").status_code for _ in range(11)]
    assert statuses[:10] == [401] * 10
    assert statuses[10] == 429


def test_login_rejects_untrusted_browser_origin(https_client, owner):
    response = https_client.post(
        "/auth/login", json={"email": owner["email"], "password": PASSWORD}, headers={"Origin": "https://evil.example"}
    )
    assert response.status_code == 403


# --- Session lifecycle ---

def _session_row(db, client):
    session_id = client.cookies.get(SESSION_COOKIE_NAME).split(".", 1)[0]
    db.expire_all()
    return db.query(models.AdminSession).filter_by(session_id=session_id).one()


def test_expired_session_never_authenticates(https_client, db, owner):
    login(https_client, owner["email"], PASSWORD)
    row = _session_row(db, https_client)
    row.expires_at = datetime.utcnow() - timedelta(seconds=1)
    db.commit()
    assert https_client.get("/admin/me").status_code == 401


def test_revoked_session_never_authenticates(https_client, db, owner):
    login(https_client, owner["email"], PASSWORD)
    row = _session_row(db, https_client)
    row.revoked_at = datetime.utcnow()
    db.commit()
    assert https_client.get("/admin/me").status_code == 401


def test_tampered_session_secret_is_rejected(https_client, owner):
    login(https_client, owner["email"], PASSWORD)
    session_id = https_client.cookies.get(SESSION_COOKIE_NAME).split(".", 1)[0]
    with TestClient(app, base_url="https://testserver") as attacker:
        forged = attacker.get("/admin/me", headers={"Cookie": f"{SESSION_COOKIE_NAME}={session_id}.forged-secret"})
        assert forged.status_code == 401


def test_logout_revokes_server_side_not_just_the_cookie(https_client, owner):
    response = login(https_client, owner["email"], PASSWORD)
    stolen_copy = https_client.cookies.get(SESSION_COOKIE_NAME)
    assert https_client.post("/auth/logout", headers=_csrf(https_client, response)).status_code == 200
    with TestClient(app, base_url="https://testserver") as attacker:
        replay = attacker.get("/admin/me", headers={"Cookie": f"{SESSION_COOKIE_NAME}={stolen_copy}"})
        assert replay.status_code == 401


def test_logout_requires_csrf_when_a_session_exists(https_client, owner):
    login(https_client, owner["email"], PASSWORD)
    assert https_client.post("/auth/logout").status_code == 403
    assert https_client.get("/admin/me").status_code == 200


def test_logout_all_revokes_every_device(db, owner):
    with TestClient(app, base_url="https://testserver") as laptop, \
         TestClient(app, base_url="https://testserver") as phone:
        laptop_login = login(laptop, owner["email"], PASSWORD)
        login(phone, owner["email"], PASSWORD)
        assert phone.get("/admin/me").status_code == 200
        assert laptop.post("/auth/logout-all", headers=_csrf(laptop, laptop_login)).status_code == 200
        assert phone.get("/admin/me").status_code == 401
        assert laptop.get("/admin/me").status_code == 401


def test_multiple_device_sessions_are_independent(db, owner):
    with TestClient(app, base_url="https://testserver") as a, TestClient(app, base_url="https://testserver") as b:
        a_login = login(a, owner["email"], PASSWORD)
        login(b, owner["email"], PASSWORD)
        a.post("/auth/logout", headers=_csrf(a, a_login))
        assert a.get("/admin/me").status_code == 401
        assert b.get("/admin/me").status_code == 200


def test_session_created_before_password_change_is_rejected_even_if_not_revoked(https_client, db, owner):
    login(https_client, owner["email"], PASSWORD)
    user = db.query(models.AdminUser).filter_by(id=owner["id"]).one()
    user.password_updated_at = datetime.utcnow() + timedelta(seconds=1)
    db.commit()
    assert https_client.get("/admin/me").status_code == 401


def test_csrf_endpoint_returns_token_only_for_a_session(https_client, owner):
    assert https_client.get("/auth/csrf").status_code == 401
    response = login(https_client, owner["email"], PASSWORD)
    assert https_client.get("/auth/csrf").json()["csrf_token"] == response.json()["csrf_token"]


# --- CSRF on cookie-authenticated writes ---

def test_cookie_authenticated_write_requires_matching_csrf(https_client, owner):
    response = login(https_client, owner["email"], PASSWORD)
    url = f"/admin/restaurant/{owner['restaurant_id']}"
    assert https_client.patch(url, json={"phone": "0111 111 1111"}).status_code == 403
    assert https_client.patch(url, json={"phone": "0111 111 1111"}, headers={"X-CSRF-Token": "wrong"}).status_code == 403
    ok = https_client.patch(url, json={"phone": "0111 111 1111"}, headers=_csrf(https_client, response))
    assert ok.status_code == 200
    assert https_client.get(url).status_code == 200  # safe methods need no CSRF header


def test_api_key_requests_are_unaffected_by_csrf(client, admin_headers):
    response = client.patch("/admin/restaurant/1", json={"phone": "01962 000000"}, headers=admin_headers)
    assert response.status_code == 200


def test_a_wrong_api_key_is_rejected_even_with_a_valid_session(https_client, owner):
    login(https_client, owner["email"], PASSWORD)
    assert https_client.get("/admin/me", headers={"X-Admin-API-Key": "wrong"}).status_code == 401


# --- Password reset ---

@pytest.fixture()
def fake(monkeypatch):
    configure_email(monkeypatch)
    return FakeResend(monkeypatch)


def _request_reset(client, email):
    return client.post("/auth/request-password-reset", json={"email": email}, headers={"Origin": ORIGIN})


def _reset(client, token, new_password):
    return client.post(
        "/auth/reset-password", json={"token": token, "new_password": new_password}, headers={"Origin": ORIGIN}
    )


def test_reset_request_response_is_uniform(https_client, owner, fake):
    known = _request_reset(https_client, owner["email"])
    unknown = _request_reset(https_client, unique_email())
    assert known.status_code == unknown.status_code == 202
    assert known.json() == unknown.json()
    assert len(fake.dispatched_to(owner["email"])) == 1
    assert len(fake.dispatched) == 1


def test_password_reset_revokes_all_sessions_and_changes_password(db, owner, fake):
    with TestClient(app, base_url="https://testserver") as device, TestClient(app, base_url="https://testserver") as c:
        login(device, owner["email"], PASSWORD)
        _request_reset(c, owner["email"])
        token = fake.last_token_for(owner["email"], "Reset your Jantar AI password")
        assert "reset-password.html#token=" in fake.dispatched[-1]["payload"]["text"]
        assert _reset(c, token, "a brand new long passphrase").status_code == 200
        assert device.get("/admin/me").status_code == 401
        assert login(c, owner["email"], PASSWORD).status_code == 401
        assert login(c, owner["email"], "a brand new long passphrase").status_code == 200
    db.expire_all()
    stored = db.query(models.PasswordResetToken).filter_by(admin_user_id=owner["id"]).all()
    assert all(token not in r.token_hash for r in stored)


def test_reset_token_is_single_use_and_expires(https_client, db, owner, fake):
    _request_reset(https_client, owner["email"])
    token = fake.last_token_for(owner["email"], "Reset")
    assert _reset(https_client, token, "first new long passphrase").status_code == 200
    assert _reset(https_client, token, "second new long passphrase").status_code == 400

    _request_reset(https_client, owner["email"])
    token2 = fake.last_token_for(owner["email"], "Reset")
    db.expire_all()
    row = db.query(models.PasswordResetToken).filter_by(admin_user_id=owner["id"], consumed_at=None).one()
    row.expires_at = datetime.utcnow() - timedelta(seconds=1)
    db.commit()
    assert _reset(https_client, token2, "third new long passphrase").status_code == 400


def test_new_reset_request_supersedes_the_previous_link(https_client, owner, fake):
    _request_reset(https_client, owner["email"])
    first = fake.last_token_for(owner["email"], "Reset")
    _request_reset(https_client, owner["email"])
    second = fake.last_token_for(owner["email"], "Reset")
    assert _reset(https_client, first, "superseded long passphrase").status_code == 400
    assert _reset(https_client, second, "current link long passphrase").status_code == 200


def test_reset_enforces_password_policy(https_client, owner, fake):
    _request_reset(https_client, owner["email"])
    token = fake.last_token_for(owner["email"], "Reset")
    assert _reset(https_client, token, "short").status_code == 422
    assert _reset(https_client, token, "now long enough!!").status_code == 200


def test_reset_request_is_rate_limited_per_email(https_client, owner, fake):
    statuses = [_request_reset(https_client, owner["email"]).status_code for _ in range(4)]
    assert statuses == [202, 202, 202, 429]


# --- Cookie clearing and CSRF rotation (cross-host CSRF delivery) ---

def _expired_cookie_names(response):
    names = set()
    for header in _set_cookie_headers(response):
        name = header.split("=", 1)[0]
        lowered = header.lower()
        if "max-age=0" in lowered or "expires=thu, 01 jan 1970" in lowered:
            assert "secure" in lowered and "path=/" in lowered and "domain=" not in lowered
            names.add(name)
    return names


def test_logout_and_logout_all_expire_both_cookies(owner):
    with TestClient(app, base_url="https://testserver") as c:
        r = login(c, owner["email"], PASSWORD)
        out = c.post("/auth/logout", headers=_csrf(c, r))
        assert _expired_cookie_names(out) == {SESSION_COOKIE_NAME, CSRF_COOKIE_NAME}
    with TestClient(app, base_url="https://testserver") as c:
        r = login(c, owner["email"], PASSWORD)
        out = c.post("/auth/logout-all", headers=_csrf(c, r))
        assert _expired_cookie_names(out) == {SESSION_COOKIE_NAME, CSRF_COOKIE_NAME}


def test_password_reset_expires_both_cookies(owner, fake):
    with TestClient(app, base_url="https://testserver") as c:
        c.post("/auth/request-password-reset", json={"email": owner["email"]}, headers={"Origin": ORIGIN})
        token = fake.last_token_for(owner["email"], "Reset")
        out = _reset(c, token, "rotated long passphrase")
        assert _expired_cookie_names(out) == {SESSION_COOKIE_NAME, CSRF_COOKIE_NAME}


def test_each_login_rotates_the_csrf_token_and_returns_it_in_json(https_client, owner):
    first = login(https_client, owner["email"], PASSWORD).json()["csrf_token"]
    second_response = login(https_client, owner["email"], PASSWORD)
    second = second_response.json()["csrf_token"]
    assert first != second
    assert https_client.cookies.get(CSRF_COOKIE_NAME) == second
    url = f"/admin/restaurant/{owner['restaurant_id']}"
    assert https_client.patch(url, json={"phone": "1"}, headers={"X-CSRF-Token": first}).status_code == 403
    assert https_client.patch(url, json={"phone": "1"}, headers={"X-CSRF-Token": second}).status_code == 200
    assert https_client.get("/auth/csrf").json()["csrf_token"] == second


def test_no_json_body_ever_contains_the_session_credential(https_client, owner):
    body = login(https_client, owner["email"], PASSWORD).text
    session_id, secret = https_client.cookies.get(SESSION_COOKIE_NAME).split(".", 1)
    assert secret not in body and session_id not in body
    assert secret not in https_client.get("/auth/csrf").text
    assert secret not in https_client.get("/admin/me").text


# --- B1: token-bearing responses must never be cached ---

def _assert_no_store(response):
    assert response.headers.get("cache-control") == "no-store"
    assert response.headers.get("pragma") == "no-cache"


def test_login_and_csrf_responses_are_never_cached(https_client, owner):
    response = login(https_client, owner["email"], PASSWORD)
    assert response.status_code == 200 and response.json()["csrf_token"]
    _assert_no_store(response)
    csrf = https_client.get("/auth/csrf")
    assert csrf.status_code == 200 and csrf.json()["csrf_token"]
    _assert_no_store(csrf)


def test_no_store_does_not_change_unrelated_endpoints(https_client, owner, client):
    login(https_client, owner["email"], PASSWORD)
    assert "cache-control" not in https_client.get("/admin/me").headers
    assert "pragma" not in https_client.get("/admin/me").headers
    assert "cache-control" not in client.get("/health").headers
