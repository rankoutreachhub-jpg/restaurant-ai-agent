"""
Phase 1 self-service signup lifecycle: signup -> email verification ->
plan confirmation -> Paddle checkout -> verified webhook -> queued
activation email -> activation -> session. Emails go to FakeResend (see
phase1_support.py); no real email is ever sent.
"""

import re
import threading

import pytest
from fastapi.testclient import TestClient

from app import models, subscription_enforcement
from app.admin_keys import KEY_PREFIX
from app.main import app
from phase1_support import (
    ORIGIN, PLAN_TO_PRICE, FakeResend, activate, configure_email, login, pay, pending_signup_for,
    post_paddle, signup, signup_until_paid, start_checkout, subscription_created, unique_email, verify,
)

PASSWORD = "correct horse battery staple"


@pytest.fixture()
def fake(monkeypatch):
    configure_email(monkeypatch)
    return FakeResend(monkeypatch)


def _restaurant_for(db, email):
    db.expire_all()
    return db.query(models.PendingSignup).filter(models.PendingSignup.owner_email == email).all()


# --- 1. Signup creates a safe, inert pending restaurant ---

def test_signup_creates_inert_pending_restaurant(client, db, fake):
    email = unique_email()
    response = signup(client, email, name="Pending Place", plan="pro")
    assert response.status_code == 202

    [row] = _restaurant_for(db, email)
    subscription = db.query(models.Subscription).filter_by(restaurant_id=row.restaurant_id).one()
    widget = db.query(models.WidgetConfig).filter_by(restaurant_id=row.restaurant_id).one()
    assert subscription.status == "pending"
    assert subscription.plan_code == "pro"
    assert subscription.provider_subscription_id is None
    assert widget.is_active is False
    assert db.query(models.AdminRestaurantAccess).filter_by(restaurant_id=row.restaurant_id).count() == 0
    # Only a hash is stored; the raw token only ever exists in the email.
    raw = fake.last_token_for(email, "Confirm your email")
    assert raw not in (row.email_verification_token_hash or "")
    assert len(row.email_verification_token_hash) == 64


def test_pending_restaurant_is_blocked_from_paid_ai_service(client, db, fake):
    email = unique_email()
    signup(client, email)
    [row] = _restaurant_for(db, email)
    with pytest.raises(Exception) as excinfo:
        subscription_enforcement.check_subscription_status_allows_service(db, row.restaurant_id)
    assert getattr(excinfo.value, "status_code", None) in (402, 403)


def test_signup_response_is_identical_for_new_and_duplicate_email(client, db, fake):
    email = unique_email()
    first = signup(client, email)
    second = signup(client, email.upper())
    assert first.status_code == second.status_code == 202
    assert first.json() == second.json()


def test_duplicate_unverified_signup_is_deduplicated(client, db, fake):
    email = unique_email()
    signup(client, email)
    old_token = fake.last_token_for(email, "Confirm your email")
    signup(client, email, name="Typo Fixed Bistro")
    assert len(_restaurant_for(db, email)) == 1
    new_token = fake.last_token_for(email, "Confirm your email")
    assert new_token != old_token
    # The superseded link no longer works; the new one does.
    stale = client.post("/signup/verify-email/confirm", json={"token": old_token}, headers={"Origin": ORIGIN})
    assert stale.status_code == 400
    fresh = client.post("/signup/verify-email/confirm", json={"token": new_token}, headers={"Origin": ORIGIN})
    assert fresh.status_code == 200


def test_concurrent_duplicate_signups_create_exactly_one_pending_restaurant(client, db, fake):
    email = unique_email()
    barrier = threading.Barrier(3)
    statuses = []

    def worker():
        with TestClient(app) as c:
            barrier.wait()
            statuses.append(signup(c, email).status_code)

    threads = [threading.Thread(target=worker) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(_restaurant_for(db, email)) == 1
    assert set(statuses) <= {202, 409}
    assert 202 in statuses


def test_signup_is_rate_limited_per_email(client, fake):
    email = unique_email()
    assert [signup(client, email).status_code for _ in range(4)] == [202, 202, 202, 429]


def test_same_email_may_start_a_second_signup_after_verifying_the_first(client, db, fake):
    email = unique_email()
    signup(client, email)
    verify(client, fake, email)
    signup(client, email, name="Second Site")
    assert len(_restaurant_for(db, email)) == 2


# --- 2. Email verification tokens ---

def test_verification_token_is_single_use(client, fake):
    email = unique_email()
    signup(client, email)
    token = fake.last_token_for(email, "Confirm your email")
    first = client.post("/signup/verify-email/confirm", json={"token": token}, headers={"Origin": ORIGIN})
    again = client.post("/signup/verify-email/confirm", json={"token": token}, headers={"Origin": ORIGIN})
    assert first.status_code == 200
    assert again.status_code == 400


def test_expired_verification_token_is_rejected(client, db, fake):
    email = unique_email()
    signup(client, email)
    token = fake.last_token_for(email, "Confirm your email")
    [row] = _restaurant_for(db, email)
    from datetime import datetime, timedelta
    row.email_verification_expires_at = datetime.utcnow() - timedelta(seconds=1)
    db.commit()
    response = client.post("/signup/verify-email/confirm", json={"token": token}, headers={"Origin": ORIGIN})
    assert response.status_code == 400


def test_concurrent_verification_consumes_token_exactly_once(client, fake):
    email = unique_email()
    signup(client, email)
    token = fake.last_token_for(email, "Confirm your email")
    barrier = threading.Barrier(5)
    results = []

    def worker():
        with TestClient(app) as c:
            barrier.wait()
            results.append(c.post("/signup/verify-email/confirm", json={"token": token}).status_code)

    threads = [threading.Thread(target=worker) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(results) == [200, 400, 400, 400, 400]


def test_get_validation_never_consumes_and_rejects_query_tokens(client, fake):
    email = unique_email()
    signup(client, email)
    token = fake.last_token_for(email, "Confirm your email")
    for _ in range(3):
        response = client.get("/signup/verify-email", headers={"X-Signup-Token": token})
        assert response.json() == {"valid": True}
    assert client.get(f"/signup/verify-email?token={token}").status_code == 400
    assert client.post("/signup/verify-email/confirm", json={"token": token}).status_code == 200
    assert client.get("/signup/verify-email", headers={"X-Signup-Token": token}).json() == {"valid": False}


def test_emailed_links_carry_token_in_fragment_not_query(client, fake):
    email = unique_email()
    signup(client, email)
    text = fake.dispatched_to(email)[-1]["payload"]["text"]
    assert "https://frontend.test/verify-email.html#token=" in text
    assert "?token=" not in text


# --- 3. Plan confirmation and checkout ---

def test_start_checkout_returns_signed_token_and_selected_plan_price(client, fake):
    email = unique_email()
    signup(client, email, plan="starter")
    verified = verify(client, fake, email)
    assert verified["selected_plan_code"] == "starter"
    checkout = start_checkout(client, verified, plan="pro")
    assert checkout["price_id"] == PLAN_TO_PRICE["pro"]
    assert checkout["customer_email"] == email
    from app.paddle_checkout_tokens import verify_checkout_token
    assert verify_checkout_token(checkout["checkout_token"]) == verified["restaurant_id"]


def test_start_checkout_rejects_forged_restaurant_id_and_bad_continuation(client, fake, second_restaurant):
    email = unique_email()
    signup(client, email)
    verified = verify(client, fake, email)
    forged = client.post(
        f"/signup/{second_restaurant}/start-checkout",
        json={"continuation_token": verified["continuation_token"], "plan_code": "growth"},
    )
    assert forged.status_code == 400
    bogus = client.post(
        f"/signup/{verified['restaurant_id']}/start-checkout",
        json={"continuation_token": "x" * 43, "plan_code": "growth"},
    )
    assert bogus.status_code == 400


# --- 4. Paddle webhook -> activation ---

def test_verified_webhook_activates_and_queues_exactly_one_activation_email(client, db, fake):
    email = unique_email()
    restaurant_id = signup_until_paid(client, fake, email, plan="growth")
    db.expire_all()
    subscription = db.query(models.Subscription).filter_by(restaurant_id=restaurant_id).one()
    assert subscription.status == "active"
    assert subscription.plan_code == "growth"
    row = pending_signup_for(db, restaurant_id)
    assert row.activation_status == "sent"
    activation_emails = [d for d in fake.dispatched_to(email) if "Activate" in d["payload"]["subject"]]
    assert len(activation_emails) == 1
    assert activation_emails[0]["key"] == f"activation-email:{row.id}:{row.activation_event_id}"


def test_paid_price_not_signup_choice_decides_the_plan(client, db, fake):
    email = unique_email()
    signup(client, email, plan="pro")
    verified = verify(client, fake, email)
    checkout = start_checkout(client, verified, plan="pro")
    # The customer actually paid for Starter (e.g. tampered in the browser).
    post_paddle(client, subscription_created(checkout["checkout_token"], price_id=PLAN_TO_PRICE["starter"]))
    db.expire_all()
    subscription = db.query(models.Subscription).filter_by(restaurant_id=verified["restaurant_id"]).one()
    assert subscription.plan_code == "starter"


def test_unmapped_price_never_activates_a_pending_signup(client, db, fake):
    email = unique_email()
    signup(client, email)
    verified = verify(client, fake, email)
    checkout = start_checkout(client, verified)
    post_paddle(client, subscription_created(checkout["checkout_token"], price_id="pri_unknown_000"))
    db.expire_all()
    subscription = db.query(models.Subscription).filter_by(restaurant_id=verified["restaurant_id"]).one()
    assert subscription.status == "pending"
    assert pending_signup_for(db, verified["restaurant_id"]).activation_status == "not_needed"
    assert not [d for d in fake.dispatched_to(email) if "Activate" in d["payload"]["subject"]]


def test_duplicate_and_additional_webhooks_never_send_a_second_activation(client, db, fake):
    email = unique_email()
    signup(client, email)
    verified = verify(client, fake, email)
    checkout = start_checkout(client, verified)
    event = subscription_created(checkout["checkout_token"], price_id=checkout["price_id"])
    post_paddle(client, event)
    post_paddle(client, event)  # exact redelivery (same event_id)
    later = subscription_created(
        None, price_id=checkout["price_id"], subscription_id=event["data"]["id"],
        occurred_at="2026-12-17T12:05:00.000000Z",
    )
    later["event_type"] = "subscription.updated"
    post_paddle(client, later)  # a different, later event for the same subscription
    activation_emails = [d for d in fake.dispatched_to(email) if "Activate" in d["payload"]["subject"]]
    assert len(activation_emails) == 1


def test_forged_unsigned_restaurant_id_cannot_activate_a_pending_signup(client, db, fake):
    email = unique_email()
    signup(client, email)
    verified = verify(client, fake, email)
    event = subscription_created(None, price_id=PLAN_TO_PRICE["pro"])
    event["data"]["custom_data"] = {"restaurant_id": verified["restaurant_id"]}
    post_paddle(client, event)
    db.expire_all()
    assert db.query(models.Subscription).filter_by(restaurant_id=verified["restaurant_id"]).one().status == "pending"


def test_stale_webhook_does_not_regress_activated_signup(client, db, fake):
    email = unique_email()
    signup(client, email)
    verified = verify(client, fake, email)
    checkout = start_checkout(client, verified)
    sub_id = "sub_stale_" + email[6:14]
    pay(client, checkout, subscription_id=sub_id, occurred_at="2026-12-17T12:10:00.000000Z")
    older = subscription_created(None, price_id=checkout["price_id"], subscription_id=sub_id,
                                 status="past_due", occurred_at="2026-12-17T12:00:00.000000Z")
    older["event_type"] = "subscription.updated"
    post_paddle(client, older)
    db.expire_all()
    assert db.query(models.Subscription).filter_by(restaurant_id=verified["restaurant_id"]).one().status == "active"


# --- 5. Activation ---

def _activation_token(fake, email):
    return fake.last_token_for(email, "Activate your Jantar AI account")


def test_activation_creates_owner_login_and_session(https_client, db, fake):
    client = https_client
    email = unique_email()
    restaurant_id = signup_until_paid(client, fake, email)
    token = _activation_token(fake, email)

    preview = client.post("/signup/activate/preview", json={"token": token}, headers={"Origin": ORIGIN})
    assert preview.status_code == 200
    assert preview.json()["existing_account"] is False

    response = activate(client, token, PASSWORD)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["restaurant_id"] == restaurant_id
    # Receptionist Task 17: each grant also lists its permissions (from app/roles.py).
    from app.roles import ROLE_PERMISSIONS
    assert body["restaurant_access"] == [{"restaurant_id": restaurant_id, "role": "owner",
                                          "permissions": sorted(ROLE_PERMISSIONS["owner"])}]
    assert body["csrf_token"]

    db.expire_all()
    user = db.query(models.AdminUser).filter_by(email=email).one()
    assert user.password_hash.startswith("$argon2id$")
    assert PASSWORD not in user.password_hash
    assert pending_signup_for(db, restaurant_id).activated_at is not None

    me = client.get("/admin/me")
    assert me.status_code == 200
    assert me.json()["auth_method"] == "session"
    assert client.get(f"/admin/restaurant/{restaurant_id}").status_code == 200


def test_activation_never_returns_or_emails_an_api_key(https_client, db, fake):
    email = unique_email()
    signup_until_paid(https_client, fake, email)
    body = activate(https_client, _activation_token(fake, email), PASSWORD).json()
    assert "api_key" not in body
    # Match the real key shape (ra_<16 hex>.<secret>) at a token boundary.
    # A bare "ra_" substring check was flaky: a random URL-safe link token
    # can contain "ra_" by chance (seen in CI run #90), but never the ".".
    api_key_shape = re.compile(rf"(?<![A-Za-z0-9_-]){KEY_PREFIX}_[0-9a-f]{{16}}\.")
    for d in fake.dispatched_to(email):
        for part in ("text", "html"):
            assert not api_key_shape.search(d["payload"].get(part) or ""), part


def test_activation_token_is_single_use_and_get_never_consumes(https_client, fake):
    email = unique_email()
    signup_until_paid(https_client, fake, email)
    token = _activation_token(fake, email)
    for _ in range(2):
        assert https_client.get("/signup/activate", headers={"X-Signup-Token": token}).status_code == 200
    assert https_client.get(f"/signup/activate?token={token}").status_code == 400
    assert activate(https_client, token, PASSWORD).status_code == 200
    assert activate(https_client, token, PASSWORD).status_code == 400


def test_activation_enforces_password_policy_without_consuming_token(https_client, fake):
    email = unique_email()
    signup_until_paid(https_client, fake, email)
    token = _activation_token(fake, email)
    assert activate(https_client, token, "short").status_code == 422
    assert activate(https_client, token, PASSWORD, confirm="different password!!").status_code == 422
    assert activate(https_client, token, PASSWORD).status_code == 200


def test_expired_activation_link_is_rejected(https_client, db, fake):
    email = unique_email()
    restaurant_id = signup_until_paid(https_client, fake, email)
    token = _activation_token(fake, email)
    row = pending_signup_for(db, restaurant_id)
    from datetime import datetime, timedelta
    row.activation_expires_at = datetime.utcnow() - timedelta(seconds=1)
    db.commit()
    assert activate(https_client, token, PASSWORD).status_code == 400


# --- 6. Existing owner adding another restaurant ---

def test_existing_owner_links_second_restaurant_with_existing_password(https_client, db, fake):
    email = unique_email()
    first_id = signup_until_paid(https_client, fake, email)
    assert activate(https_client, _activation_token(fake, email), PASSWORD).status_code == 200

    second_id = signup_until_paid(https_client, fake, email)
    token = _activation_token(fake, email)
    preview = https_client.post("/signup/activate/preview", json={"token": token}, headers={"Origin": ORIGIN})
    assert preview.json()["existing_account"] is True

    response = activate(https_client, token, PASSWORD, confirm="")
    assert response.status_code == 200, response.text
    assert response.json()["linked_existing_account"] is True

    db.expire_all()
    users = db.query(models.AdminUser).filter_by(email=email).all()
    assert len(users) == 1
    grants = {a.restaurant_id for a in users[0].restaurant_access}
    assert grants == {first_id, second_id}


def test_wrong_password_never_links_and_never_consumes_the_token(https_client, db, fake):
    email = unique_email()
    signup_until_paid(https_client, fake, email)
    activate(https_client, _activation_token(fake, email), PASSWORD)
    second_id = signup_until_paid(https_client, fake, email)
    token = _activation_token(fake, email)

    wrong = activate(https_client, token, "a completely wrong password")
    assert wrong.status_code == 401
    db.expire_all()
    assert db.query(models.AdminRestaurantAccess).filter_by(restaurant_id=second_id).count() == 0
    assert pending_signup_for(db, second_id).activated_at is None
    # The right password still works afterwards.
    assert activate(https_client, token, PASSWORD).status_code == 200


def test_platform_admin_email_cannot_be_linked_as_restaurant_owner(https_client, db, fake):
    from phase1_support import create_password_user
    email = unique_email("platform")
    create_password_user(db, email, PASSWORD, platform_role="support_admin")
    signup_until_paid(https_client, fake, email)
    response = activate(https_client, _activation_token(fake, email), PASSWORD)
    assert response.status_code == 409


def test_new_owner_can_log_in_after_activation(https_client, fake):
    email = unique_email()
    signup_until_paid(https_client, fake, email)
    activate(https_client, _activation_token(fake, email), PASSWORD)
    with TestClient(app, base_url="https://testserver") as fresh:
        assert login(fresh, email, PASSWORD).status_code == 200
        assert fresh.get("/admin/me").json()["email"] == email


def test_full_flow_never_logs_tokens_passwords_or_emails(https_client, fake, caplog):
    import logging
    caplog.set_level(logging.DEBUG)
    email = unique_email()
    signup(https_client, email)
    verification_token = fake.last_token_for(email, "Confirm your email")
    verified = verify(https_client, fake, email)
    checkout = start_checkout(https_client, verified)
    pay(https_client, checkout)
    activation_token = _activation_token(fake, email)
    session_body = activate(https_client, activation_token, PASSWORD).json()
    session_cookie = https_client.cookies.get("__Host-session")
    login(https_client, email, PASSWORD)
    https_client.post("/auth/request-password-reset", json={"email": email}, headers={"Origin": ORIGIN})
    reset_token = fake.last_token_for(email, "Reset your Jantar AI password")
    https_client.post("/auth/reset-password", json={"token": reset_token, "new_password": PASSWORD + " v2"},
                      headers={"Origin": ORIGIN})

    log_text = caplog.text
    for secret in (verification_token, verified["continuation_token"], checkout["checkout_token"],
                   activation_token, reset_token, PASSWORD, session_body["csrf_token"],
                   session_cookie.split(".", 1)[1], email):
        assert secret not in log_text


def test_activation_response_is_never_cached(https_client, fake):
    email = unique_email()
    signup_until_paid(https_client, fake, email)
    response = activate(https_client, _activation_token(fake, email), PASSWORD)
    assert response.status_code == 200 and response.json()["csrf_token"]
    assert response.headers.get("cache-control") == "no-store"
    assert response.headers.get("pragma") == "no-cache"
