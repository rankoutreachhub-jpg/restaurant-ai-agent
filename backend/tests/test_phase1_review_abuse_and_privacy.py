"""
Regression tests for PR #21 review findings M3 (verification-email abuse)
and M4 (owner login email must never become public restaurant info).

No test here sends a real email (FakeResend) or reaches Cloudflare
(app.signup_abuse._siteverify is replaced).
"""

from datetime import timedelta

import httpx
import pytest

from app import config, knowledge, models, signup_abuse
from app.database import SessionLocal
from app.signup_tokens import utcnow
from phase1_support import (
    ORIGIN, FakeResend, configure_email, create_password_user, signup_until_paid, unique_email,
)


@pytest.fixture()
def fake(monkeypatch):
    configure_email(monkeypatch)
    return FakeResend(monkeypatch)


def _post_signup(client, email, **extra):
    body = {"restaurant_name": "Abuse Test Bistro", "owner_email": email, "plan_code": "growth"}
    body.update(extra)
    return client.post("/signup/restaurants", json=body, headers={"Origin": ORIGIN})


def _pending_count(email):
    db = SessionLocal()
    try:
        return db.query(models.PendingSignup).filter(models.PendingSignup.owner_email == email).count()
    finally:
        db.close()


def _emails_sent_in_last_hour():
    db = SessionLocal()
    try:
        since = utcnow() - timedelta(hours=1)
        return (
            db.query(models.AuditEvent)
            .filter(models.AuditEvent.action.in_(signup_abuse.EMAIL_SENDING_ACTIONS),
                    models.AuditEvent.created_at >= since)
            .count()
        )
    finally:
        db.close()


@pytest.fixture()
def turnstile(monkeypatch):
    """Enable Turnstile with dummy keys and capture siteverify calls."""
    monkeypatch.setattr(config, "TURNSTILE_SITE_KEY", "test-site-key-not-real")
    monkeypatch.setattr(config, "TURNSTILE_SECRET_KEY", "test-secret-not-real")
    calls = []
    state = {"result": {"success": True}}

    def fake_siteverify(form):
        calls.append(form)
        if isinstance(state["result"], Exception):
            raise state["result"]
        return state["result"]

    monkeypatch.setattr(signup_abuse, "_siteverify", fake_siteverify)
    return calls, state


# --- M3: honeypot ---

def test_honeypot_returns_uniform_response_but_creates_and_sends_nothing(client, fake):
    email = unique_email("bot")
    real = _post_signup(client, unique_email("human"))
    trapped = _post_signup(client, email, website="http://spam.example")
    assert trapped.status_code == real.status_code == 202
    assert trapped.json() == real.json()
    assert _pending_count(email) == 0
    assert fake.dispatched_to(email) == []


# --- M3: CAPTCHA (optional, fail closed) ---

def test_signup_config_exposes_site_key_only_when_captcha_is_enabled(client, monkeypatch):
    assert client.get("/signup/config").json() == {"turnstile_site_key": None}
    monkeypatch.setattr(config, "TURNSTILE_SITE_KEY", "public-site-key")
    assert client.get("/signup/config").json() == {"turnstile_site_key": None}  # secret missing → off
    monkeypatch.setattr(config, "TURNSTILE_SECRET_KEY", "server-secret")
    body = client.get("/signup/config").json()
    assert body == {"turnstile_site_key": "public-site-key"}
    assert "server-secret" not in str(body)


def test_captcha_disabled_by_default_keeps_signup_usable(client, fake):
    email = unique_email()
    assert _post_signup(client, email).status_code == 202
    assert _pending_count(email) == 1
    assert len(fake.dispatched_to(email)) == 1


@pytest.mark.parametrize("token", [None, "", "   "])
def test_captcha_enabled_rejects_missing_token_without_calling_verifier(client, fake, turnstile, token):
    calls, _ = turnstile
    email = unique_email()
    response = _post_signup(client, email, captcha_token=token)
    assert response.status_code == 400
    assert calls == []
    assert _pending_count(email) == 0
    assert fake.dispatched_to(email) == []


def test_captcha_enabled_rejects_invalid_token(client, fake, turnstile):
    calls, state = turnstile
    state["result"] = {"success": False, "error-codes": ["invalid-input-response"]}
    email = unique_email()
    assert _post_signup(client, email, captcha_token="bad-token").status_code == 400
    assert len(calls) == 1
    assert _pending_count(email) == 0
    assert fake.dispatched_to(email) == []


def test_captcha_fails_closed_when_verifier_unreachable(client, fake, turnstile):
    _, state = turnstile
    state["result"] = httpx.ConnectError("network down")
    email = unique_email()
    assert _post_signup(client, email, captcha_token="any-token").status_code == 400
    assert _pending_count(email) == 0


def test_captcha_enabled_accepts_valid_token_and_sends_secret_server_side(client, fake, turnstile):
    calls, _ = turnstile
    email = unique_email()
    assert _post_signup(client, email, captcha_token="good-token").status_code == 202
    assert _pending_count(email) == 1
    assert calls[0]["secret"] == "test-secret-not-real"
    assert calls[0]["response"] == "good-token"


# --- M3: global hourly email budget ---

def test_global_budget_blocks_signup_with_uniform_503_before_anything_is_created(client, fake, monkeypatch):
    monkeypatch.setattr(config, "SIGNUP_EMAIL_HOURLY_BUDGET", _emails_sent_in_last_hour() + 1)
    first = unique_email()
    assert _post_signup(client, first).status_code == 202
    second = unique_email()
    blocked = _post_signup(client, second)
    assert blocked.status_code == 503
    assert blocked.headers.get("Retry-After") == "900"
    assert _pending_count(second) == 0
    assert fake.dispatched_to(second) == []


def test_global_budget_response_is_identical_for_known_and_unknown_emails(client, fake, monkeypatch):
    known = unique_email()
    assert _post_signup(client, known).status_code == 202
    monkeypatch.setattr(config, "SIGNUP_EMAIL_HOURLY_BUDGET", _emails_sent_in_last_hour())
    before = len(fake.dispatched)
    responses = []
    for path in ("/signup/resend-verification", "/signup/resend-activation"):
        for email in (known, unique_email("unknown")):
            r = client.post(path, json={"email": email}, headers={"Origin": ORIGIN})
            responses.append((r.status_code, r.json()))
    assert {status for status, _ in responses} == {503}
    assert len({str(body) for _, body in responses}) == 1
    assert len(fake.dispatched) == before


def test_honeypot_hits_do_not_consume_the_email_budget(client, fake):
    before = _emails_sent_in_last_hour()
    for _ in range(3):
        assert _post_signup(client, unique_email("bot"), website="x").status_code == 202
    assert _emails_sent_in_last_hour() == before


# --- M4: owner login email is private ---

def _context_for(restaurant_id):
    db = SessionLocal()
    try:
        return knowledge.build_restaurant_context(db, restaurant_id)
    finally:
        db.close()


def _restaurant_email(restaurant_id):
    db = SessionLocal()
    try:
        return db.get(models.Restaurant, restaurant_id).email
    finally:
        db.close()


def test_signup_without_contact_email_never_publishes_owner_login_email(client, fake):
    owner = unique_email("private-owner")
    rid = signup_until_paid(client, fake, owner)
    assert _restaurant_email(rid) == ""
    context = _context_for(rid)
    assert owner not in context
    assert "EMAIL:" not in context


def test_signup_with_separate_contact_email_publishes_only_that(client, fake):
    owner = unique_email("private-owner")
    contact = unique_email("bookings")
    assert _post_signup(client, owner, contact_email=contact).status_code == 202
    db = SessionLocal()
    try:
        row = db.query(models.PendingSignup).filter_by(owner_email=owner).one()
        rid = row.restaurant_id
    finally:
        db.close()
    assert _restaurant_email(rid) == contact
    context = _context_for(rid)
    assert f"EMAIL: {contact}" in context
    assert owner not in context


def test_contact_email_equal_to_owner_login_email_is_suppressed(client, fake):
    owner = unique_email("same")
    assert _post_signup(client, owner, contact_email=owner.upper()).status_code == 202
    db = SessionLocal()
    try:
        rid = db.query(models.PendingSignup).filter_by(owner_email=owner).one().restaurant_id
    finally:
        db.close()
    assert owner not in _context_for(rid).lower()


def test_login_email_of_any_user_with_access_is_suppressed_later(client, db):
    """An owner who later sets the public email to a staff member's
    sign-in address still does not publish it."""
    restaurant = models.Restaurant(name="Later Edit Bistro", address="1 St", phone="1", email="")
    db.add(restaurant)
    db.commit()
    staff_login = unique_email("staff")
    create_password_user(db, staff_login, "a-long-enough-password-123",
                         restaurant_roles=[(restaurant.id, "staff")])
    restaurant.email = staff_login
    db.commit()
    assert staff_login not in _context_for(restaurant.id)


def test_operator_created_restaurant_contact_email_still_shown(client, db):
    restaurant = models.Restaurant(name="Operator Bistro", address="2 St", phone="2",
                                   email="hello@operator-bistro.example")
    db.add(restaurant)
    db.commit()
    assert "EMAIL: hello@operator-bistro.example" in _context_for(restaurant.id)
