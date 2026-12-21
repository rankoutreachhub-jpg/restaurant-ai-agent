"""
Hardening Batch 2, B2-1 — rate limits behind a shared client IP.

On Railway without TRUSTED_PROXY_CIDRS every visitor reaches the app from
the proxy's address, so each per-IP limiter is one bucket for everybody.
These tests run every request from ONE address to model exactly that, and
prove:
  - successful sign-ins / valid tokens never use up the shared bucket;
  - password guessing is still limited, and the per-email limits are never
    bypassed — not even by a solved CAPTCHA;
  - with Turnstile on, a real user can get past a flooded per-IP bucket;
  - password-reset spam cannot block sign-ins;
  - anonymous admin-API floods cannot throttle authenticated tenants, while
    the guessable superadmin key keeps its per-IP brute-force limit;
  - the limiter cannot be made to grow without bound.
No real Cloudflare, Paddle or email call is made.
"""

from contextlib import contextmanager

import pytest
from fastapi.testclient import TestClient

from app import config, rate_limit, signup_abuse
from app.main import app
from app.rate_limit import RateLimiter
from phase1_support import (
    ORIGIN, FakeResend, configure_email, create_password_user, signup_until_paid, unique_email,
)

SHARED_IP = "100.64.0.7"   # what every visitor looks like behind the proxy
PASSWORD = "a-long-enough-password-123"


@contextmanager
def visitor(ip=SHARED_IP, https=False):
    """A brand-new browser (no cookies) arriving from `ip`."""
    base = "https://testserver" if https else "http://testserver"
    with TestClient(app, client=(ip, 50000), base_url=base) as c:
        yield c


def _login(email, password, **extra):
    with visitor() as c:
        return c.post("/auth/login", json={"email": email, "password": password, **extra},
                      headers={"Origin": ORIGIN})


@pytest.fixture()
def owner(db):
    email = unique_email("owner")
    create_password_user(db, email, PASSWORD)
    return email


@pytest.fixture()
def turnstile(monkeypatch):
    monkeypatch.setattr(config, "TURNSTILE_SITE_KEY", "test-site-key")
    monkeypatch.setattr(config, "TURNSTILE_SECRET_KEY", "test-secret-key")
    monkeypatch.setattr(signup_abuse, "_siteverify",
                        lambda form: {"success": form.get("response") == "human-token"})


def _flood_login_failures(n=10):
    for _ in range(n):
        assert _login(unique_email("guess"), "wrong-password-xx").status_code == 401


# --- Login ---

def test_successful_sign_ins_never_fill_the_shared_bucket(owner):
    statuses = [_login(owner, PASSWORD).status_code for _ in range(25)]
    assert statuses == [200] * 25


def test_password_guessing_is_still_limited_without_turnstile(owner):
    _flood_login_failures()
    response = _login(owner, PASSWORD)          # even the right password,
    assert response.status_code == 429          # from an untrusted browser
    assert response.json()["detail"] != "sign_in_challenge_required"


def test_turnstile_lets_a_real_user_past_a_flooded_bucket(owner, turnstile):
    _flood_login_failures()
    blocked = _login(owner, PASSWORD)
    assert blocked.status_code == 429 and blocked.json()["detail"] == "sign_in_challenge_required"
    assert _login(owner, PASSWORD, captcha_token="bot-guess").status_code == 429
    assert _login(owner, PASSWORD, captcha_token="human-token").status_code == 200


def test_captcha_never_bypasses_the_per_email_limits(owner, turnstile):
    for _ in range(10):  # targeted guessing of one account from one address
        _login(owner, "wrong-password-xx", captcha_token="human-token")
    response = _login(owner, PASSWORD, captcha_token="human-token")
    assert response.status_code == 429
    assert "Too many failed sign-in attempts" in response.json()["detail"]


def test_password_reset_spam_cannot_block_sign_ins(owner, monkeypatch):
    configure_email(monkeypatch)
    FakeResend(monkeypatch)
    with visitor() as c:
        for _ in range(12):
            c.post("/auth/request-password-reset", json={"email": unique_email("x")}, headers={"Origin": ORIGIN})
    assert _login(owner, PASSWORD).status_code == 200


# --- Token endpoints (256-bit single-use tokens) ---

def test_invalid_token_floods_are_throttled_but_valid_links_still_work(monkeypatch):
    configure_email(monkeypatch)
    fake = FakeResend(monkeypatch)
    email = unique_email()
    with visitor(https=True) as c:
        signup_until_paid(c, fake, email)
    token = fake.last_token_for(email, "Activate")
    with visitor() as c:
        statuses = [c.post("/signup/activate/preview", json={"token": "x" * 43},
                           headers={"Origin": ORIGIN}).status_code for _ in range(22)]
        assert statuses[:20] == [400] * 20 and statuses[20:] == [429, 429]
        # A real user's valid link from the same (shared) address still works.
        assert c.post("/signup/activate/preview", json={"token": token}, headers={"Origin": ORIGIN}).status_code == 200


def test_valid_token_submissions_never_count(monkeypatch):
    configure_email(monkeypatch)
    fake = FakeResend(monkeypatch)
    email = unique_email()
    with visitor(https=True) as c:
        signup_until_paid(c, fake, email)
    token = fake.last_token_for(email, "Activate")
    with visitor() as c:
        for _ in range(30):
            assert c.post("/signup/activate/preview", json={"token": token}, headers={"Origin": ORIGIN}).status_code == 200


# --- Signup creation ---

def test_signup_per_ip_limit_still_applies_without_turnstile(monkeypatch):
    configure_email(monkeypatch)
    FakeResend(monkeypatch)
    with visitor() as c:
        statuses = [c.post("/signup/restaurants", json={"restaurant_name": "R", "owner_email": unique_email(),
                                                        "plan_code": "growth"},
                           headers={"Origin": ORIGIN}).status_code for _ in range(11)]
    assert statuses[:10] == [202] * 10 and statuses[10] == 429


def test_turnstile_verified_signups_are_not_blocked_by_the_shared_bucket(monkeypatch, turnstile):
    configure_email(monkeypatch)
    FakeResend(monkeypatch)
    with visitor() as c:
        def post(token):
            return c.post("/signup/restaurants", json={"restaurant_name": "R", "owner_email": unique_email(),
                                                       "plan_code": "growth", "captcha_token": token},
                          headers={"Origin": ORIGIN}).status_code
        assert [post("bot-guess") for _ in range(15)] == [400] * 15
        assert [post("human-token") for _ in range(12)] == [202] * 12


# --- Admin API ---

def test_anonymous_admin_flood_cannot_throttle_an_authenticated_tenant(scoped_admin_key, second_restaurant):
    _, headers = scoped_admin_key([second_restaurant])
    with visitor() as c:
        flood = [c.get(f"/admin/restaurant/{second_restaurant}").status_code for _ in range(31)]
        assert flood[-1] == 429                                  # anonymous callers still limited per IP
        assert c.get(f"/admin/restaurant/{second_restaurant}", headers=headers).status_code == 200


def test_tenant_is_limited_by_its_own_traffic(scoped_admin_key, second_restaurant):
    _, headers = scoped_admin_key([second_restaurant])
    with visitor() as c:
        statuses = [c.get(f"/admin/restaurant/{second_restaurant}", headers=headers).status_code for _ in range(31)]
    assert statuses[:30] == [200] * 30 and statuses[30] == 429


def test_superadmin_key_keeps_its_per_ip_brute_force_limit(admin_headers):
    with visitor() as c:
        for _ in range(30):
            c.get("/admin/restaurant/1", headers={"X-Admin-API-Key": "guess-of-the-operator-key"})
        assert c.get("/admin/restaurant/1", headers=admin_headers).status_code == 429


def test_random_well_formed_keys_get_401_and_never_block_real_tenants(scoped_admin_key, second_restaurant):
    import secrets
    _, headers = scoped_admin_key([second_restaurant])
    with visitor() as c:
        for _ in range(40):
            fake_key = f"ra_{secrets.token_hex(8)}.{secrets.token_urlsafe(32)}"
            assert c.get(f"/admin/restaurant/{second_restaurant}",
                         headers={"X-Admin-API-Key": fake_key}).status_code == 401
        assert c.get(f"/admin/restaurant/{second_restaurant}", headers=headers).status_code == 200


def test_admin_limiter_key_never_contains_the_credential():
    from starlette.requests import Request
    key = "ra_" + "a" * 16 + "." + "b" * 43
    req = Request({"type": "http", "method": "GET", "path": "/", "query_string": b"",
                   "headers": [(b"x-admin-api-key", key.encode())], "client": (SHARED_IP, 1)})
    derived = rate_limit._admin_key(req)
    assert key not in derived and "b" * 10 not in derived and derived.startswith("admin-key:")


# --- Limiter memory ---

def test_reading_a_key_never_creates_it():
    limiter = RateLimiter(max_requests=3, window_seconds=60, name="t")
    for i in range(100):
        assert limiter.is_limited(f"probe-{i}") is False
    assert len(limiter._hits) == 0


def test_expired_keys_are_swept_once_the_table_is_large(monkeypatch):
    clock = {"now": 1000.0}
    monkeypatch.setattr(rate_limit.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(rate_limit, "MAX_TRACKED_KEYS", 50)
    limiter = RateLimiter(max_requests=3, window_seconds=60, name="t")
    for i in range(200):
        limiter.record(f"old-{i}")
    clock["now"] += 61                      # every old key is now outside the window
    limiter.record("fresh")
    assert set(limiter._hits) == {"fresh"}
    for i in range(3):
        limiter.record("victim")
    assert limiter.is_limited("victim")     # live keys are never swept away


def test_anonymous_admin_flood_cannot_throttle_a_signed_in_session(owner):
    with visitor(https=True) as user:
        assert user.post("/auth/login", json={"email": owner, "password": PASSWORD},
                         headers={"Origin": ORIGIN}).status_code == 200
        with visitor() as anonymous:
            flood = [anonymous.get("/admin/me").status_code for _ in range(31)]
        assert flood[-1] == 429
        assert user.get("/admin/me").status_code == 200
