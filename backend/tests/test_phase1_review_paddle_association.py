"""
Review fixes H1 (late Paddle webhook association) and H2 (cleanup must
never delete a paying customer), plus recovery of paid-but-unassociated
events. Every Paddle event below is correctly signed and goes through the
real POST /webhooks/paddle; time is advanced by patching the clock.
"""

import json
import time
import uuid
from datetime import datetime, timedelta

import pytest

from app import models, paddle_checkout_tokens
from app.database import SessionLocal
from app.signup_cleanup import cleanup_abandoned_signups
from phase1_support import (
    ORIGIN, PLAN_TO_PRICE, FakeResend, configure_email, create_password_user, login, post_paddle,
    signup, start_checkout, subscription_created, unique_email, verify,
)


@pytest.fixture()
def fake(monkeypatch):
    configure_email(monkeypatch)
    return FakeResend(monkeypatch)


def _checkout(client, fake, plan="growth"):
    email = unique_email()
    signup(client, email, plan=plan)
    verified = verify(client, fake, email)
    checkout = start_checkout(client, verified, plan)
    return email, verified, checkout


def _later(monkeypatch, seconds):
    real = time.time
    monkeypatch.setattr(paddle_checkout_tokens.time, "time", lambda: real() + seconds)


def _event(checkout, verified=None, *, subscription_id=None, event_id=None, **kwargs):
    payload = subscription_created(checkout["checkout_token"], price_id=checkout["price_id"],
                                   subscription_id=subscription_id, event_id=event_id, **kwargs)
    if verified is not None:
        payload["data"]["custom_data"]["signup_reference"] = verified["checkout_reference"]
    return payload


def _state(restaurant_id):
    db = SessionLocal()
    try:
        sub = db.query(models.Subscription).filter_by(restaurant_id=restaurant_id).one()
        signup_row = db.query(models.PendingSignup).filter_by(restaurant_id=restaurant_id).one()
        return sub.status, sub.provider_subscription_id, signup_row.activation_status
    finally:
        db.close()


def _activation_emails(fake, email):
    return [d for d in fake.dispatched_to(email) if "Activate" in d["payload"]["subject"]]


# --- H1: the signup reference survives late delivery ---

@pytest.mark.parametrize("delay_seconds", [16 * 60, 3 * 24 * 3600])
def test_delayed_webhook_with_signup_reference_still_activates(client, fake, monkeypatch, delay_seconds):
    email, verified, checkout = _checkout(client, fake)
    _later(monkeypatch, delay_seconds)
    assert post_paddle(client, _event(checkout, verified)).status_code == 200
    status, provider_sub, activation = _state(verified["restaurant_id"])
    assert status == "active" and provider_sub and activation == "sent"
    assert len(_activation_emails(fake, email)) == 1


def test_reference_is_stored_only_as_a_hash(client, fake):
    _, verified, _ = _checkout(client, fake)
    db = SessionLocal()
    row = db.query(models.PendingSignup).filter_by(restaurant_id=verified["restaurant_id"]).one()
    db.close()
    assert verified["checkout_reference"] not in (row.checkout_reference_hash or "")
    assert len(row.checkout_reference_hash) == 64
    assert row.checkout_started_at is not None


def test_unknown_or_forged_reference_never_associates(client, fake, monkeypatch):
    _, verified, checkout = _checkout(client, fake)
    _later(monkeypatch, 16 * 60)
    payload = _event(checkout)
    payload["data"]["custom_data"]["signup_reference"] = uuid.uuid4().hex + uuid.uuid4().hex
    post_paddle(client, payload)
    assert _state(verified["restaurant_id"])[0] == "pending"


def test_reference_only_resolves_to_its_own_tenant(client, fake, monkeypatch):
    _, verified_a, checkout_a = _checkout(client, fake)
    _, verified_b, _ = _checkout(client, fake)
    _later(monkeypatch, 16 * 60)
    post_paddle(client, _event(checkout_a, verified_a))
    assert _state(verified_a["restaurant_id"])[0] == "active"
    assert _state(verified_b["restaurant_id"])[0] == "pending"


def test_reference_replay_cannot_relink_an_established_restaurant(client, fake):
    _, verified, checkout = _checkout(client, fake)
    post_paddle(client, _event(checkout, verified, subscription_id="sub_original_" + uuid.uuid4().hex[:8]))
    original = _state(verified["restaurant_id"])[1]
    # Someone replays the reference with a brand-new Paddle subscription
    # (e.g. to later cancel it and knock the restaurant offline).
    replay = _event(checkout, verified, subscription_id="sub_attacker_" + uuid.uuid4().hex[:8])
    replay["data"]["custom_data"].pop("checkout_token")
    post_paddle(client, replay)
    status, provider_sub, _ = _state(verified["restaurant_id"])
    assert provider_sub == original and status == "active"


def test_invalid_signature_is_rejected_before_any_association(client, fake, monkeypatch):
    _, verified, checkout = _checkout(client, fake)
    raw = json.dumps(_event(checkout, verified)).encode()
    response = client.post("/webhooks/paddle", content=raw, headers={"Paddle-Signature": "ts=1;h1=" + "0" * 64})
    assert response.status_code == 401
    assert _state(verified["restaurant_id"])[0] == "pending"


def test_duplicate_delayed_event_is_applied_once(client, fake, monkeypatch):
    email, verified, checkout = _checkout(client, fake)
    _later(monkeypatch, 16 * 60)
    event = _event(checkout, verified)
    post_paddle(client, event)
    post_paddle(client, event)
    db = SessionLocal()
    rows = db.query(models.PaddleWebhookEvent).filter_by(event_id=event["event_id"]).count()
    applied = db.query(models.SubscriptionEvent).filter_by(
        restaurant_id=verified["restaurant_id"], event_type="paddle_subscription.created").count()
    db.close()
    assert rows == 1 and applied == 1
    assert len(_activation_emails(fake, email)) == 1


def test_stale_late_event_does_not_regress_state(client, fake, monkeypatch):
    _, verified, checkout = _checkout(client, fake)
    sub_id = "sub_stale_" + uuid.uuid4().hex[:8]
    post_paddle(client, _event(checkout, verified, subscription_id=sub_id, occurred_at="2026-12-18T12:10:00.000000Z"))
    _later(monkeypatch, 2 * 3600)
    older = _event(checkout, verified, subscription_id=sub_id, status="past_due",
                   occurred_at="2026-12-18T12:00:00.000000Z")
    older["event_type"] = "subscription.updated"
    post_paddle(client, older)
    assert _state(verified["restaurant_id"])[0] == "active"


# --- H2: cleanup never deletes a paying customer; payment stays recoverable ---

def test_h1_then_cleanup_after_eight_days_keeps_restaurant_and_payment_recoverable(
    client, fake, monkeypatch, admin_headers
):
    """The exact review scenario: an OLD client sends only the 15-minute
    checkout token, Paddle delivers 16 minutes late, the event is
    unassociated — then cleanup runs eight days later."""
    email, verified, checkout = _checkout(client, fake)
    rid = verified["restaurant_id"]
    _later(monkeypatch, 16 * 60)
    event = _event(checkout)  # no signup_reference: the pre-fix behaviour
    post_paddle(client, event)
    assert _state(rid)[0] == "pending"

    result = cleanup_abandoned_signups(now=datetime.utcnow() + timedelta(days=8), session_factory=SessionLocal)
    db = SessionLocal()
    assert db.query(models.Restaurant).filter_by(id=rid).first() is not None
    db.close()
    assert result.get("skipped_checkout_started_needs_reconciliation", 0) >= 1

    listed = client.get("/admin/platform/paddle-events", headers=admin_headers).json()
    mine = [e for e in listed if e["event_id"] == event["event_id"]]
    assert mine and mine[0]["indicated_restaurant_id"] == rid and mine[0]["applied"] is False

    reconciled = client.post(f"/admin/platform/paddle-events/{mine[0]['id']}/reconcile", headers=admin_headers)
    assert reconciled.status_code == 200
    assert reconciled.json() == {"outcome": "reconciled", "restaurant_id": rid, "new_status": "active"}
    status, provider_sub, activation = _state(rid)
    assert status == "active" and provider_sub == event["data"]["id"] and activation == "sent"
    assert len(_activation_emails(fake, email)) == 1

    db = SessionLocal()
    row = db.query(models.PaddleWebhookEvent).filter_by(event_id=event["event_id"]).all()
    audit = db.query(models.AuditEvent).filter_by(action="platform.paddle_event_reconcile", restaurant_id=rid).count()
    db.close()
    assert len(row) == 1 and row[0].applied is True and row[0].restaurant_id == rid  # same row, no duplicate
    assert audit == 1


def test_cleanup_also_protects_via_unassociated_event_without_checkout_marker(client, fake, monkeypatch):
    _, verified, checkout = _checkout(client, fake)
    rid = verified["restaurant_id"]
    _later(monkeypatch, 16 * 60)
    post_paddle(client, _event(checkout))
    db = SessionLocal()
    db.query(models.PendingSignup).filter_by(restaurant_id=rid).update({"checkout_started_at": None})
    db.commit()
    db.close()
    result = cleanup_abandoned_signups(now=datetime.utcnow() + timedelta(days=8), session_factory=SessionLocal)
    assert result.get("skipped_unassociated_payment_event", 0) >= 1
    db = SessionLocal()
    assert db.query(models.Restaurant).filter_by(id=rid).first() is not None
    db.close()


def test_reconcile_is_idempotent_and_redelivery_stays_a_duplicate(client, fake, monkeypatch, admin_headers):
    _, verified, checkout = _checkout(client, fake)
    _later(monkeypatch, 16 * 60)
    event = _event(checkout)
    post_paddle(client, event)
    event_db_id = [e for e in client.get("/admin/platform/paddle-events", headers=admin_headers).json()
                   if e["event_id"] == event["event_id"]][0]["id"]
    first = client.post(f"/admin/platform/paddle-events/{event_db_id}/reconcile", headers=admin_headers).json()
    second = client.post(f"/admin/platform/paddle-events/{event_db_id}/reconcile", headers=admin_headers).json()
    assert first["outcome"] == "reconciled" and second["outcome"] == "already_associated"
    post_paddle(client, event)  # Paddle redelivers the same event_id
    db = SessionLocal()
    assert db.query(models.PaddleWebhookEvent).filter_by(event_id=event["event_id"]).count() == 1
    assert db.query(models.SubscriptionEvent).filter_by(
        restaurant_id=verified["restaurant_id"], event_type="paddle_subscription.created").count() == 1
    db.close()


def test_reconcile_refuses_events_without_a_cryptographic_link(client, admin_headers, second_restaurant):
    forged = subscription_created(None, price_id=PLAN_TO_PRICE["pro"])
    forged["data"]["custom_data"] = {"restaurant_id": second_restaurant}  # bare id: never trusted
    post_paddle(client, forged)
    event_db_id = [e for e in client.get("/admin/platform/paddle-events", headers=admin_headers).json()
                   if e["event_id"] == forged["event_id"]][0]["id"]
    result = client.post(f"/admin/platform/paddle-events/{event_db_id}/reconcile", headers=admin_headers).json()
    assert result["outcome"] == "no_cryptographic_link"


def test_reconcile_refuses_a_restaurant_linked_to_another_subscription(client, fake, monkeypatch, admin_headers):
    _, verified, checkout = _checkout(client, fake)
    post_paddle(client, _event(checkout, verified, subscription_id="sub_first_" + uuid.uuid4().hex[:8]))
    _later(monkeypatch, 16 * 60)
    other = _event(checkout, subscription_id="sub_second_" + uuid.uuid4().hex[:8])
    post_paddle(client, other)
    event_db_id = [e for e in client.get("/admin/platform/paddle-events", headers=admin_headers).json()
                   if e["event_id"] == other["event_id"]][0]["id"]
    result = client.post(f"/admin/platform/paddle-events/{event_db_id}/reconcile", headers=admin_headers).json()
    assert result["outcome"] == "restaurant_linked_to_other_subscription"


def test_only_super_admin_can_reconcile(client, https_client, admin_headers, second_restaurant, db):
    support = unique_email("support")
    create_password_user(db, support, "support review passphrase", platform_role="support_admin")
    owner = unique_email()
    create_password_user(db, owner, "owner review passphrase", restaurant_roles=[(second_restaurant, "owner")])
    for email, password in ((support, "support review passphrase"), (owner, "owner review passphrase")):
        r = login(https_client, email, password)
        headers = {"X-CSRF-Token": r.json()["csrf_token"], "Origin": ORIGIN}
        assert https_client.post("/admin/platform/paddle-events/1/reconcile", headers=headers).status_code == 403
    r = login(https_client, support, "support review passphrase")
    assert https_client.get("/admin/platform/paddle-events").status_code == 200


@pytest.mark.parametrize("custom_data", [["not", "a", "dict"], "string", {"checkout_token": "é.ü"},
                                         {"signup_reference": 12345}, {"checkout_token": 7}])
def test_malformed_stored_custom_data_never_breaks_indication(db, custom_data):
    from app.paddle_webhooks import restaurant_indicated_by_event
    assert restaurant_indicated_by_event(db, {"data": {"custom_data": custom_data}}) is None
    assert restaurant_indicated_by_event(db, {"data": "nope"}) is None
    assert restaurant_indicated_by_event(db, []) is None
