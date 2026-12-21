"""
Hardening Batch 2, B2-4 — activation email resend.

  - Resending re-delivers the SAME still-valid link: the link already in
    the inbox keeps working (an anonymous resend can't invalidate it).
  - Activation stays single-use.
  - Re-deliveries per link are capped; the public endpoint is rate limited
    per email and answers identically for known and unknown emails.
  - Concurrent resends never produce two different links.
  - An expired link is replaced by a new one (covered in test_phase1_outbox).
FakeResend models Resend's Idempotency-Key contract; no real email is sent.
"""

from datetime import timedelta

import pytest

from app import account_provisioning as outbox
from app import models
from app.database import SessionLocal
from app.signup_tokens import utcnow
from phase1_support import ORIGIN, FakeResend, activate, configure_email, signup_until_paid, unique_email

PASSWORD = "a-long-enough-password-123"


@pytest.fixture()
def fake(monkeypatch):
    configure_email(monkeypatch)
    return FakeResend(monkeypatch)


def _activation_emails(fake, email):
    return [d for d in fake.dispatched_to(email) if "Activate" in d["payload"]["subject"]]


def _resend(client, email):
    return client.post("/signup/resend-activation", json={"email": email}, headers={"Origin": ORIGIN})


def _row(restaurant_id):
    db = SessionLocal()
    try:
        return db.query(models.PendingSignup).filter_by(restaurant_id=restaurant_id).one()
    finally:
        db.close()


def _preview(client, token):
    return client.post("/signup/activate/preview", json={"token": token}, headers={"Origin": ORIGIN})


def test_resend_keeps_the_existing_link_valid_and_delivers_it_again(https_client, fake):
    email = unique_email()
    rid = signup_until_paid(https_client, fake, email)
    first = fake.last_token_for(email, "Activate")
    assert _resend(https_client, email).status_code == 202
    emails = _activation_emails(fake, email)
    assert len(emails) == 2                                    # a fresh email really went out
    assert fake.last_token_for(email, "Activate") == first     # ... with the same link
    assert _preview(https_client, first).status_code == 200    # the original link still works
    assert _row(rid).activation_delivery_seq == 1
    assert emails[0]["key"] != emails[1]["key"]


def test_repeated_resends_never_invalidate_and_are_rate_limited_per_email(https_client, fake):
    email = unique_email()
    signup_until_paid(https_client, fake, email)
    first = fake.last_token_for(email, "Activate")
    statuses = [_resend(https_client, email).status_code for _ in range(5)]
    assert statuses[:3] == [202] * 3 and statuses[3:] == [429, 429]   # per-email limit
    assert _preview(https_client, first).status_code == 200
    assert {fake.last_token_for(email, "Activate")} == {first}


def test_activation_remains_single_use_after_resends(https_client, fake):
    email = unique_email()
    signup_until_paid(https_client, fake, email)
    token = fake.last_token_for(email, "Activate")
    _resend(https_client, email)
    assert activate(https_client, token, PASSWORD).status_code == 200
    assert activate(https_client, token, PASSWORD).status_code == 400
    assert _preview(https_client, token).status_code == 400
    before = len(_activation_emails(fake, email))
    assert _resend(https_client, email).status_code == 202     # uniform answer...
    assert len(_activation_emails(fake, email)) == before      # ...but nothing is sent


def test_redeliveries_per_link_are_capped(fake):
    db = SessionLocal()
    try:
        restaurant = models.Restaurant(name="Cap Bistro", address="", phone="", email="")
        db.add(restaurant)
        db.flush()
        db.add(models.Subscription(restaurant_id=restaurant.id, plan_code="growth", status="active"))
        now = utcnow()
        row = models.PendingSignup(restaurant_id=restaurant.id, owner_email=unique_email(),
                                   email_verification_token_hash="h", email_verification_expires_at=now,
                                   email_verified_at=now, created_at=now)
        db.add(row)
        db.flush()
        assert outbox.queue_activation(db, row, now=now)
        row.activation_status = outbox.STATUS_SENT
        db.commit()
        outcomes = []
        for i in range(outbox.MAX_REDELIVERIES_PER_LINK + 2):
            outcomes.append(outbox.request_activation_resend(db, row, now=now + timedelta(minutes=i)))
            row.activation_status = outbox.STATUS_SENT     # as if each re-delivery was sent
            db.commit()
        cap = outbox.MAX_REDELIVERIES_PER_LINK
        assert outcomes[:cap] == ["redelivered_same_link"] * cap
        assert outcomes[cap:] == ["redelivery_limit_reached"] * 2
        assert row.activation_delivery_seq == cap
    finally:
        db.close()


def test_unknown_and_known_emails_get_identical_answers(https_client, fake):
    known = unique_email()
    signup_until_paid(https_client, fake, known)
    a = _resend(https_client, known)
    b = _resend(https_client, unique_email("nobody"))
    assert (a.status_code, a.json()) == (b.status_code, b.json())


def test_concurrent_resends_never_create_two_links(https_client, fake):
    email = unique_email()
    rid = signup_until_paid(https_client, fake, email)
    token = fake.last_token_for(email, "Activate")
    s1, s2 = SessionLocal(), SessionLocal()
    try:
        r1 = s1.query(models.PendingSignup).filter_by(restaurant_id=rid).one()
        r2 = s2.query(models.PendingSignup).filter_by(restaurant_id=rid).one()
        assert outbox.request_activation_resend(s1, r1) == "redelivered_same_link"
        assert outbox.request_activation_resend(s2, r2) == "redelivered_same_link"
        s1.commit()
        s2.commit()   # both read seq 0: same key, so Resend sends ONE email
    finally:
        s1.close()
        s2.close()
    db = SessionLocal()
    try:
        assert outbox.attempt_activation_send(db, _row(rid).id) == "sent"
    finally:
        db.close()
    assert {fake.last_token_for(email, "Activate")} == {token}
    assert len(_activation_emails(fake, email)) == 2
    assert _preview(https_client, token).status_code == 200


def test_resend_while_sending_changes_nothing(https_client, fake):
    email = unique_email()
    rid = signup_until_paid(https_client, fake, email)
    db = SessionLocal()
    try:
        row = db.query(models.PendingSignup).filter_by(restaurant_id=rid).one()
        row.activation_status = outbox.STATUS_SENDING
        db.commit()
        assert outbox.request_activation_resend(db, row) == "in_progress"
        assert row.activation_delivery_seq == 0
    finally:
        db.close()
