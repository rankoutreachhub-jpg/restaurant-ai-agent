"""
Activation-email transactional outbox: atomic claims, leases, retries,
the stable Resend Idempotency-Key, and the 24-hour rule.

Provider behaviour is simulated by phase1_support.FakeResend, which
models Resend's DOCUMENTED idempotency contract. These tests prove our
code is correct given that contract; they are not evidence about
Resend's real servers. Time is injected (`now=`), never slept.
"""

import threading
from datetime import datetime, timedelta

import pytest

from app import account_provisioning as outbox
from app import email_client, models
from app.database import SessionLocal
from app.signup_tokens import generate_token, utcnow
from phase1_support import FakeResend, ORIGIN, configure_email, unique_email

T0 = datetime(2026, 12, 17, 12, 0, 0)


@pytest.fixture()
def fake(monkeypatch):
    configure_email(monkeypatch)
    return FakeResend(monkeypatch)


def make_queued(db, now=T0):
    email = unique_email()
    restaurant = models.Restaurant(name="Outbox Diner", address="", phone="", email=email)
    db.add(restaurant)
    db.flush()
    db.add(models.Subscription(restaurant_id=restaurant.id, plan_code="growth", status="active"))
    _, verification_hash = generate_token()
    row = models.PendingSignup(
        restaurant_id=restaurant.id, owner_email=email,
        email_verification_token_hash=verification_hash,
        email_verification_expires_at=now + timedelta(days=1), email_verified_at=now, created_at=now,
    )
    db.add(row)
    db.flush()
    assert outbox.queue_activation(db, row, now=now) is True
    db.commit()
    return row.id, email


def load(db, row_id):
    db.expire_all()
    return db.query(models.PendingSignup).filter_by(id=row_id).one()


def send(row_id, now):
    db = SessionLocal()
    try:
        return outbox.attempt_activation_send(db, row_id, now=now)
    finally:
        db.close()


def keys(fake):
    return {c["key"] for c in fake.calls}


# --- Static safety properties ---

def test_lease_is_longer_than_the_worst_case_request_and_schedule_fits_the_window():
    assert email_client.MAX_REQUEST_SECONDS < outbox.LEASE_DURATION.total_seconds()
    worst = sum(outbox.RETRY_BACKOFF[: outbox.MAX_ACTIVATION_ATTEMPTS - 1], timedelta())
    assert worst < outbox.AUTOMATIC_SEND_WINDOW < outbox.PROVIDER_IDEMPOTENCY_WINDOW == timedelta(hours=24)
    assert outbox.MAX_ACTIVATION_ATTEMPTS == 5


def test_queue_activation_is_idempotent(db):
    row_id, _ = make_queued(db)
    row = load(db, row_id)
    event_id = row.activation_event_id
    assert outbox.queue_activation(db, row, now=T0 + timedelta(minutes=5)) is False
    assert load(db, row_id).activation_event_id == event_id


# --- 1/2. Racing workers: exactly one atomic claim ---

def test_two_workers_racing_for_the_same_row_only_one_claims(db, fake):
    row_id, _ = make_queued(db)
    barrier = threading.Barrier(2)
    leases = []

    def worker():
        session = SessionLocal()
        try:
            barrier.wait()
            leases.append(outbox.claim_activation(session, row_id, T0))
        finally:
            session.close()

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sum(1 for lease in leases if lease) == 1
    row = load(db, row_id)
    assert row.activation_status == "sending"
    assert row.activation_attempts == 1


def test_racing_full_send_attempts_reach_the_provider_once(db, fake):
    row_id, _ = make_queued(db)
    barrier = threading.Barrier(3)
    outcomes = []

    def worker():
        barrier.wait()
        outcomes.append(send(row_id, T0))

    threads = [threading.Thread(target=worker) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(outcomes) == ["not_claimed", "not_claimed", "sent"]
    assert len(fake.calls) == 1
    assert len(fake.dispatched) == 1


# --- 3/4. Lease expiry recovery vs. a live lease ---

def test_live_lease_is_not_reclaimed(db, fake):
    row_id, _ = make_queued(db)
    assert outbox.claim_activation(db, row_id, T0)  # worker A holds the lease
    assert send(row_id, T0 + timedelta(seconds=30)) == "not_claimed"
    assert fake.calls == []


def test_expired_lease_is_recovered_and_marked_uncertain(db, fake):
    row_id, _ = make_queued(db)
    assert outbox.claim_activation(db, row_id, T0)  # worker A dies holding it
    assert send(row_id, T0 + timedelta(seconds=61)) == "sent"
    row = load(db, row_id)
    assert row.activation_status == "sent"
    assert row.activation_attempts == 2
    assert row.activation_outcome_uncertain is True


# --- 5. Stale worker cannot overwrite a newer result ---

def test_stale_worker_cannot_overwrite_a_newer_workers_result(db, fake):
    row_id, _ = make_queued(db)
    lease_a = outbox.claim_activation(db, row_id, T0)
    assert send(row_id, T0 + timedelta(seconds=61)) == "sent"  # worker B
    assert outbox._finish(db, row_id, lease_a, activation_status="failed", activation_last_error="x") is False
    assert load(db, row_id).activation_status == "sent"


# --- The owner's critical scenario: A in flight while B reclaims ---

def test_inflight_worker_and_reclaiming_worker_cause_one_provider_dispatch(db, fake):
    """Worker A's request is still in flight at the provider when its
    lease expires; worker B reclaims and sends; then A's request also
    completes. The DB lease cannot stop A's request — the stable
    Idempotency-Key is what makes the provider dispatch only once."""
    row_id, _ = make_queued(db)
    original_post = fake._post
    nested = {"done": False}

    def post_with_reclaim_during_flight(url, headers=None, json=None, timeout=None):
        if not nested["done"]:
            nested["done"] = True
            # While A's request is "in flight", B reclaims and sends.
            assert send(row_id, T0 + timedelta(seconds=61)) == "sent"
        return original_post(url, headers=headers, json=json, timeout=timeout)

    email_client.httpx.post = post_with_reclaim_during_flight  # restored by monkeypatch teardown
    outcome_a = send(row_id, T0)

    assert outcome_a == "stale_result_discarded"
    assert len(fake.calls) == 2
    assert len(keys(fake)) == 1
    assert len(fake.dispatched) == 1
    assert load(db, row_id).activation_status == "sent"


# --- Stable key, identical payload, retries ---

def test_retries_reuse_the_same_key_and_identical_payload(db, fake):
    row_id, _ = make_queued(db)
    fake.script = ["connect_fail", "http_500", "ok"]
    assert send(row_id, T0) == "retry_scheduled"
    assert send(row_id, T0 + timedelta(minutes=1)) == "retry_scheduled"
    assert send(row_id, T0 + timedelta(minutes=6)) == "sent"
    row = load(db, row_id)
    assert keys(fake) == {f"activation-email:{row.id}:{row.activation_event_id}"}
    assert len({repr(sorted(c["payload"].items())) for c in fake.calls}) == 1
    assert len(fake.dispatched) == 1


def test_future_retry_time_is_respected(db, fake):
    row_id, _ = make_queued(db)
    fake.script = ["connect_fail"]
    send(row_id, T0)
    assert load(db, row_id).next_attempt_at == T0 + timedelta(minutes=1)
    assert send(row_id, T0 + timedelta(seconds=59)) == "not_claimed"
    assert send(row_id, T0 + timedelta(seconds=61)) == "sent"


def test_backoff_schedule_is_1_5_15_60_minutes(db, fake):
    row_id, _ = make_queued(db)
    fake.script = ["connect_fail"] * 4
    now = T0
    for expected_gap in (1, 5, 15, 60):
        send(row_id, now)
        next_at = load(db, row_id).next_attempt_at
        assert next_at - now == timedelta(minutes=expected_gap)
        now = next_at


# --- 4. Provider accepted, client timed out ---

def test_accepted_then_timeout_is_resolved_by_the_idempotent_retry(db, fake):
    row_id, _ = make_queued(db)
    fake.script = ["accept_then_timeout", "ok"]
    assert send(row_id, T0) == "retry_scheduled"
    row = load(db, row_id)
    assert row.activation_outcome_uncertain is True
    assert row.activation_last_error == "timeout_after_send"
    assert send(row_id, T0 + timedelta(minutes=1)) == "sent"
    assert len(fake.calls) == 2
    assert len(fake.dispatched) == 1  # the retry got the provider's original result


def test_concurrent_same_key_409_is_treated_as_uncertain_and_retried(db, fake):
    row_id, _ = make_queued(db)
    fake.script = ["concurrent_409"]
    assert send(row_id, T0) == "retry_scheduled"
    assert load(db, row_id).activation_outcome_uncertain is True


# --- Retry exhaustion and terminal states ---

def test_five_definite_failures_end_in_failed_with_no_sixth_attempt(db, fake):
    row_id, _ = make_queued(db)
    fake.script = ["connect_fail"] * 5
    now = T0
    for _ in range(5):
        send(row_id, now)
        now = now + timedelta(hours=5)
    row = load(db, row_id)
    assert row.activation_status == "failed"
    assert row.activation_outcome_uncertain is False
    assert send(row_id, now) == "not_claimed"
    assert len(fake.calls) == 5


def test_exhaustion_after_an_uncertain_attempt_ends_in_uncertain(db, fake):
    row_id, _ = make_queued(db)
    fake.script = ["http_500"] + ["connect_fail"] * 4
    now = T0
    for _ in range(5):
        send(row_id, now)
        now = now + timedelta(hours=5)
    assert load(db, row_id).activation_status == "uncertain"


def test_permanent_error_is_not_retried(db, fake):
    row_id, _ = make_queued(db)
    fake.script = ["http_422"]
    assert send(row_id, T0) == "failed"
    assert send(row_id, T0 + timedelta(hours=1)) == "not_claimed"
    assert len(fake.calls) == 1


# --- The 24-hour rule ---

def test_no_automatic_retry_of_an_uncertain_send_after_the_window(db, fake):
    row_id, _ = make_queued(db)
    fake.script = ["accept_then_timeout"]
    send(row_id, T0)
    # Retry was due at T0+1m but nothing ran until after the 23h safe window.
    late = T0 + outbox.AUTOMATIC_SEND_WINDOW + timedelta(seconds=1)
    assert send(row_id, late) == "not_claimed"
    outbox.finalize_stuck_activations(db, late)
    row = load(db, row_id)
    assert row.activation_status == "uncertain"
    assert row.activation_last_error == "idempotency_window_closed"
    assert send(row_id, late + timedelta(days=1)) == "not_claimed"
    assert len(fake.calls) == 1


def test_dead_sender_on_final_attempt_is_finalized_as_uncertain(db, fake):
    row_id, _ = make_queued(db)
    fake.script = ["connect_fail"] * 4
    now = T0
    for _ in range(4):
        send(row_id, now)
        now = now + timedelta(hours=2)
    assert outbox.claim_activation(db, row_id, now)  # 5th attempt's worker dies
    outbox.finalize_stuck_activations(db, now + timedelta(seconds=61))
    row = load(db, row_id)
    assert row.activation_status == "uncertain"
    assert row.activation_lease_token is None


def test_safe_manual_recovery_of_an_uncertain_event_redelivers_the_still_valid_link(https_client, db, fake):
    # Hardening Batch 2 (B2-4). The 24h automatic window has closed with an
    # "uncertain" outcome, but the LINK is still valid (72h): a manual
    # resend re-delivers that same link under a new Idempotency-Key, so the
    # recipient gets a fresh email and any earlier copy keeps working.
    # Anchored to the real clock (the preview calls use real time).
    start = utcnow() - timedelta(hours=25)
    row_id, email = make_queued(db, now=start)
    fake.script = ["accept_then_timeout"]
    send(row_id, start)
    late = start + timedelta(hours=25)
    outbox.finalize_stuck_activations(db, late)
    old = load(db, row_id)
    old_event, old_key = old.activation_event_id, f"activation-email:{old.id}:{old.activation_event_id}"
    old_token = fake.last_token_for(email, "Activate")

    assert outbox.request_activation_resend(db, old, now=late) == "redelivered_same_link"
    db.commit()
    assert send(row_id, late) == "sent"
    new = load(db, row_id)
    assert new.activation_event_id == old_event
    assert fake.calls[-1]["key"] == old_key + ":resend-1"
    assert fake.last_token_for(email, "Activate") == old_token
    assert https_client.post("/signup/activate/preview", json={"token": old_token}, headers={"Origin": ORIGIN}).status_code == 200


def test_manual_recovery_after_the_link_expired_issues_a_new_link(https_client, db, fake):
    # The link itself has expired (72h): only a NEW link can help, and the
    # old one stays dead.
    start = utcnow() - timedelta(hours=80)
    row_id, email = make_queued(db, now=start)
    assert send(row_id, start) == "sent"
    old = load(db, row_id)
    old_event = old.activation_event_id
    old_token = fake.last_token_for(email, "Activate")
    now = utcnow()
    assert outbox.request_activation_resend(db, old, now=now) == "reissued_new_event"
    db.commit()
    assert send(row_id, now) == "sent"
    new = load(db, row_id)
    assert new.activation_event_id != old_event and new.activation_delivery_seq == 0
    new_token = fake.last_token_for(email, "Activate")
    assert new_token != old_token
    assert https_client.post("/signup/activate/preview", json={"token": old_token}, headers={"Origin": ORIGIN}).status_code == 400
    assert https_client.post("/signup/activate/preview", json={"token": new_token}, headers={"Origin": ORIGIN}).status_code == 200


# --- Manual resend semantics ---

def test_manual_resend_of_the_same_logical_event_reuses_the_same_key(db, fake):
    row_id, _ = make_queued(db)
    fake.script = ["connect_fail"] * 5
    now = T0
    for _ in range(5):
        send(row_id, now)
        now += timedelta(hours=1)
    row = load(db, row_id)
    assert row.activation_status == "failed"
    event_id = row.activation_event_id

    assert outbox.request_activation_resend(db, row, now=now) == "requeued_same_event"
    db.commit()
    assert send(row_id, now) == "sent"
    assert load(db, row_id).activation_event_id == event_id
    assert len(keys(fake)) == 1
    assert len(fake.dispatched) == 1


def test_manual_resend_of_a_queued_event_just_makes_it_due_now(db, fake):
    row_id, _ = make_queued(db)
    fake.script = ["connect_fail"]
    send(row_id, T0)
    row = load(db, row_id)
    assert outbox.request_activation_resend(db, row, now=T0 + timedelta(seconds=5)) == "requeued_same_event"
    db.commit()
    assert send(row_id, T0 + timedelta(seconds=5)) == "sent"
    assert len(keys(fake)) == 1


def test_resend_after_a_sent_email_redelivers_the_same_link_with_a_distinct_key(db, fake):
    # Hardening Batch 2 (B2-4): the link is still valid, so the resend
    # delivers the SAME link (same event, same token) in a fresh email —
    # a distinct Idempotency-Key, so Resend really sends it.
    row_id, email = make_queued(db)
    send(row_id, T0)
    row = load(db, row_id)
    first_key, first_event = fake.calls[-1]["key"], row.activation_event_id
    first_token = fake.last_token_for(email, "Activate")
    assert outbox.request_activation_resend(db, row, now=T0 + timedelta(hours=1)) == "redelivered_same_link"
    db.commit()
    send(row_id, T0 + timedelta(hours=1))
    assert fake.calls[-1]["key"] != first_key
    assert len(fake.dispatched) == 2
    assert load(db, row_id).activation_event_id == first_event
    assert fake.last_token_for(email, "Activate") == first_token


def test_customer_resend_endpoint_uses_the_same_policy(client, db, fake):
    # The HTTP endpoint uses the real clock, so this row must be created
    # relative to the real "now" — not the fixed T0, whose activation link
    # has long expired (which correctly forces a NEW event; CI run #90).
    now = utcnow()
    row_id, email = make_queued(db, now=now)
    fake.script = ["http_422"]
    send(row_id, now)
    assert load(db, row_id).activation_status == "failed"
    before = load(db, row_id).activation_event_id
    response = client.post("/signup/resend-activation", json={"email": email}, headers={"Origin": ORIGIN})
    assert response.status_code == 202
    row = load(db, row_id)
    assert row.activation_event_id == before
    assert row.activation_status == "sent"


def test_resend_endpoint_response_is_uniform_for_unknown_email(client, fake):
    known = client.post("/signup/resend-activation", json={"email": unique_email()}, headers={"Origin": ORIGIN})
    assert known.status_code == 202


# --- Configuration, sweep, and terminology ---

def test_nothing_is_attempted_when_sending_is_not_configured(db, monkeypatch):
    fake = FakeResend(monkeypatch)
    row_id, _ = make_queued(db)
    assert send(row_id, T0) == "not_configured"
    assert load(db, row_id).activation_status == "queued"
    assert fake.calls == []


def test_sweep_processes_only_due_rows(db, fake):
    due_id, _ = make_queued(db, now=T0)
    later_id, _ = make_queued(db, now=T0)
    row = load(db, later_id)
    row.next_attempt_at = T0 + timedelta(minutes=10)
    db.commit()
    outbox.run_activation_outbox_sweep(now=T0, session_factory=SessionLocal)
    assert load(db, due_id).activation_status == "sent"
    assert load(db, later_id).activation_status == "queued"


def test_sent_means_provider_accepted_never_inbox_delivered():
    statuses = {outbox.STATUS_NOT_NEEDED, outbox.STATUS_QUEUED, outbox.STATUS_SENDING,
                outbox.STATUS_SENT, outbox.STATUS_FAILED, outbox.STATUS_UNCERTAIN}
    assert not any("deliver" in s for s in statuses)
    assert "does not mean" in email_client.__doc__ and "inbox" in email_client.__doc__
