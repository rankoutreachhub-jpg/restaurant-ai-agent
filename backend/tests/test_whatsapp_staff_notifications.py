"""
Receptionist Task 9 — staff notifications for WhatsApp bookings, and a
bounded retry for transient staff-email failures (all channels).

Real message processing (app/whatsapp_processing.py) and the real
notification task run; Gemini, the WhatsApp Send API and the final email
send (email_client.send_email) are fakes, so no real message or email is
ever sent. Retry waits are recorded, never slept.
"""

import itertools
import logging

import pytest

from app import config, email_client, models, staff_booking_notifications as sbn, whatsapp_client
from app.whatsapp_processing import process_incoming_message

import test_staff_booking_notifications as t8
import test_whatsapp_booking as wa

outbox = t8.outbox                      # re-exported fixture
FakeGemini = t8.FakeGemini
_staff, _args, _booking, _markers = t8._staff, t8._args, t8._booking, t8._markers

_ids = itertools.count(1)


def _number(whatsapp_number, restaurant_id):
    """A WhatsApp number id unique to this test (mappings persist across tests)."""
    n = next(_ids)
    return whatsapp_number(restaurant_id, phone_number_id=f"10000000009{n:05d}",
                           display_phone_number=f"+1555009{n:04d}")


def _message(text="Book me a table", sender="447911400001"):
    return wa._text_message(f"wamid.task9.{next(_ids)}", sender, text)


@pytest.fixture()
def wa_replies(monkeypatch):
    return wa._stub_send_ok(monkeypatch)


@pytest.fixture()
def no_wait(monkeypatch):
    """Record retry waits instead of sleeping; the clock only moves by them."""
    waits, clock = [], {"t": 1000.0}

    def fake_sleep(seconds):
        waits.append(seconds)
        clock["t"] += seconds

    monkeypatch.setattr(sbn, "_sleep", fake_sleep)
    monkeypatch.setattr(sbn, "_monotonic", lambda: clock["t"])
    return waits


def _failing_staff_sends(monkeypatch, outbox, errors):
    """Staff sends raise the given errors in order, then succeed (recorded)."""
    recorder, queue, attempts = email_client.send_email, list(errors), []

    def send(**kwargs):
        if kwargs["log_label"].startswith("staff_booking"):
            attempts.append(kwargs)
            if queue:
                raise queue.pop(0)
        return recorder(**kwargs)

    monkeypatch.setattr(email_client, "send_email", send)
    return attempts


# --- WhatsApp: successful booking ---------------------------------------------

def test_whatsapp_booking_notifies_this_restaurants_staff(
    client, monkeypatch, db, second_restaurant, whatsapp_number, outbox, wa_replies
):
    owner = _staff(second_restaurant, "owner")
    front_desk = _staff(second_restaurant, "front_desk")
    _staff(second_restaurant, "kitchen_staff")
    pnid = _number(whatsapp_number, second_restaurant)
    FakeGemini(monkeypatch, _args(customer="WA Guest", phone="07700 900444", email="wa@example.com"))

    process_incoming_message(pnid, _message())

    booking = _booking(db, second_restaurant, "WA Guest")
    assert booking is not None and booking.status == "confirmed"
    staff = outbox.staff()
    assert {e["to"] for e in staff} == {owner, front_desk} and len(staff) == 2
    text = staff[0]["text"]
    assert "through the WhatsApp" in text and f"Booking reference: #{booking.id}" in text
    assert "Customer: WA Guest" in text and "Phone: 07700 900444" in text and "Email: wa@example.com" in text
    assert outbox.customer() == []                          # WhatsApp still sends no customer email
    assert len(wa_replies) == 1                             # the customer's WhatsApp reply, as before
    assert _markers(db, booking.id) == 1


def test_failed_whatsapp_booking_notifies_nobody(
    client, monkeypatch, db, second_restaurant, whatsapp_number, outbox, wa_replies
):
    _staff(second_restaurant, "owner")
    pnid = _number(whatsapp_number, second_restaurant)
    FakeGemini(monkeypatch, _args(customer="WA Closed", booking_time="03:00"), final_text="Sorry, we're closed.")
    process_incoming_message(pnid, _message())
    assert _booking(db, second_restaurant, "WA Closed") is None
    assert outbox == []


def test_whatsapp_conversation_without_a_booking_notifies_nobody(
    client, monkeypatch, second_restaurant, whatsapp_number, outbox, wa_replies
):
    _staff(second_restaurant, "owner")
    pnid = _number(whatsapp_number, second_restaurant)
    FakeGemini(monkeypatch, None, final_text="We open at noon.")
    process_incoming_message(pnid, _message("When do you open?"))
    assert outbox == [] and len(wa_replies) == 1


# --- A saved booking is notified even when the reply fails afterwards ----------

def test_staff_are_told_about_a_saved_booking_even_if_the_whatsapp_reply_fails(
    client, monkeypatch, db, second_restaurant, whatsapp_number, outbox
):
    owner = _staff(second_restaurant, "owner")
    pnid = _number(whatsapp_number, second_restaurant)

    def send_fails(*args, **kwargs):
        raise whatsapp_client.WhatsAppSendError("simulated Meta outage")

    monkeypatch.setattr(whatsapp_client, "send_text_message", send_fails)
    FakeGemini(monkeypatch, _args(customer="WA Reply Lost"))
    message = _message()

    process_incoming_message(pnid, message)

    booking = _booking(db, second_restaurant, "WA Reply Lost")
    assert booking is not None                              # never reversed
    # Existing semantics unchanged: the turn is NOT persisted when the reply fails.
    assert db.query(models.Message).filter_by(external_message_id=message["id"]).count() == 0
    assert [e["to"] for e in outbox.staff()] == [owner]


def test_staff_are_told_about_a_saved_booking_even_if_the_ai_reply_fails(
    client, monkeypatch, db, second_restaurant, whatsapp_number, outbox, wa_replies
):
    owner = _staff(second_restaurant, "owner")
    pnid = _number(whatsapp_number, second_restaurant)
    FakeGemini(monkeypatch, _args(customer="WA AI Failed"), fail_second=True)
    process_incoming_message(pnid, _message())
    booking = _booking(db, second_restaurant, "WA AI Failed")
    assert booking is not None
    # Receptionist Task 17: the customer is now told what was saved (was: nothing).
    assert len(wa_replies) == 1 and f"reference #{booking.id}" in wa_replies[0][2]
    assert [e["to"] for e in outbox.staff()] == [owner]


# --- Tenant isolation ------------------------------------------------------------

def test_whatsapp_booking_reaches_only_the_owning_restaurants_staff(
    client, monkeypatch, admin_headers, db, second_restaurant, whatsapp_number, outbox, wa_replies
):
    mine = _staff(second_restaurant, "owner")
    other = t8._new_restaurant(client, admin_headers, "WhatsApp Neighbour")
    theirs = _staff(other, "manager")
    pnid_other = _number(whatsapp_number, other)
    FakeGemini(monkeypatch, _args(customer="Neighbour WA Guest"))

    process_incoming_message(pnid_other, _message())

    assert _booking(db, other, "Neighbour WA Guest") is not None
    assert _booking(db, second_restaurant, "Neighbour WA Guest") is None
    assert [e["to"] for e in outbox.staff()] == [theirs]
    assert "WhatsApp Neighbour" in outbox.staff()[0]["text"]
    assert mine not in {e["to"] for e in outbox}


def test_no_eligible_staff_means_no_email_and_the_booking_stands(
    client, monkeypatch, db, second_restaurant, whatsapp_number, outbox, wa_replies
):
    _staff(second_restaurant, "waiter")
    pnid = _number(whatsapp_number, second_restaurant)
    FakeGemini(monkeypatch, _args(customer="WA Nobody"))
    process_incoming_message(pnid, _message())
    booking = _booking(db, second_restaurant, "WA Nobody")
    assert booking is not None and outbox == [] and _markers(db, booking.id) == 0


# --- Duplicates --------------------------------------------------------------------

def test_redelivered_webhook_message_notifies_once(
    client, monkeypatch, db, second_restaurant, whatsapp_number, outbox, wa_replies
):
    _staff(second_restaurant, "owner")
    pnid = _number(whatsapp_number, second_restaurant)
    message = _message()
    FakeGemini(monkeypatch, _args(customer="WA Redelivered"))
    process_incoming_message(pnid, message)
    process_incoming_message(pnid, message)                 # Meta retries the same webhook
    assert len(outbox.staff()) == 1


def test_retried_message_after_a_lost_reply_does_not_double_notify(
    client, monkeypatch, db, second_restaurant, whatsapp_number, outbox
):
    """The first attempt booked but its reply failed (turn not persisted),
    so a redelivery is processed again: the duplicate-booking guard rejects
    it and no second notification is sent."""
    _staff(second_restaurant, "owner")
    pnid = _number(whatsapp_number, second_restaurant)
    message = _message()
    args = _args(customer="WA Twice")

    monkeypatch.setattr(whatsapp_client, "send_text_message",
                        lambda *a, **k: (_ for _ in ()).throw(whatsapp_client.WhatsAppSendError("down")))
    FakeGemini(monkeypatch, args)
    process_incoming_message(pnid, message)
    wa._stub_send_ok(monkeypatch)
    FakeGemini(monkeypatch, args, final_text="You already have that booking.")
    process_incoming_message(pnid, message)

    assert db.query(models.Booking).filter_by(restaurant_id=second_restaurant, customer_name="WA Twice").count() == 1
    assert len(outbox.staff()) == 1


# --- Retry ----------------------------------------------------------------------------

@pytest.mark.parametrize("error", [
    email_client.EmailTransientError("connect failed", "connect_failed"),
    email_client.EmailTransientError("rate limited", "rate_limited"),
    email_client.EmailUncertainError("timed out after sending", "timeout_after_send"),
    email_client.EmailUncertainError("provider 503", "http_503"),
])
def test_transient_failure_is_retried_with_the_same_key_then_succeeds(
    client, monkeypatch, db, second_restaurant, whatsapp_number, outbox, wa_replies, no_wait, error
):
    owner = _staff(second_restaurant, "owner")
    pnid = _number(whatsapp_number, second_restaurant)
    attempts = _failing_staff_sends(monkeypatch, outbox, [error])
    FakeGemini(monkeypatch, _args(customer="WA Retry OK"))

    process_incoming_message(pnid, _message())

    booking = _booking(db, second_restaurant, "WA Retry OK")
    assert len(attempts) == 2 and no_wait == [2.0]
    assert attempts[0]["idempotency_key"] == attempts[1]["idempotency_key"]   # provider de-duplicates
    assert [e["to"] for e in outbox.staff()] == [owner]
    assert _markers(db, booking.id) == 1


def test_retries_stop_at_the_attempt_limit_and_the_booking_stands(
    client, monkeypatch, db, second_restaurant, whatsapp_number, outbox, wa_replies, no_wait
):
    _staff(second_restaurant, "owner")
    pnid = _number(whatsapp_number, second_restaurant)
    attempts = _failing_staff_sends(monkeypatch, outbox, [email_client.EmailTransientError("down", "connect_failed")] * 10)
    FakeGemini(monkeypatch, _args(customer="WA Gives Up"))

    process_incoming_message(pnid, _message())

    booking = _booking(db, second_restaurant, "WA Gives Up")
    assert booking is not None and booking.status == "confirmed"
    assert len(attempts) == sbn.MAX_SEND_ATTEMPTS == 3
    assert no_wait == list(sbn.RETRY_BACKOFF_SECONDS) == [2.0, 5.0]
    assert outbox.staff() == [] and _markers(db, booking.id) == 0           # never recorded as notified
    assert len(wa_replies) == 1                                             # customer reply unaffected


@pytest.mark.parametrize("error", [
    email_client.EmailPermanentError("rejected", "http_422"),
    email_client.EmailPermanentError("payload mismatch", "idempotency_payload_mismatch"),
    email_client.EmailNotConfiguredError("not configured", "not_configured"),
    RuntimeError("unexpected bug"),
])
def test_permanent_failures_are_never_retried(
    client, monkeypatch, db, second_restaurant, whatsapp_number, outbox, wa_replies, no_wait, error
):
    _staff(second_restaurant, "owner")
    pnid = _number(whatsapp_number, second_restaurant)
    attempts = _failing_staff_sends(monkeypatch, outbox, [error])
    FakeGemini(monkeypatch, _args(customer="WA Permanent"))

    process_incoming_message(pnid, _message())

    booking = _booking(db, second_restaurant, "WA Permanent")
    assert booking is not None
    assert len(attempts) == 1 and no_wait == []
    assert outbox.staff() == [] and _markers(db, booking.id) == 0


def test_retry_budget_caps_total_waiting_but_every_recipient_gets_a_first_try(
    client, monkeypatch, db, second_restaurant, whatsapp_number, outbox, wa_replies, no_wait
):
    first = _staff(second_restaurant, "owner")
    second = _staff(second_restaurant, "manager")
    monkeypatch.setattr(sbn, "RETRY_BUDGET_SECONDS", 3.0)    # room for one 2s wait only
    recorder, attempts = email_client.send_email, []

    def send(**kwargs):
        if kwargs["log_label"].startswith("staff_booking"):
            attempts.append(kwargs["to_email"])
            if kwargs["to_email"] == first:
                raise email_client.EmailTransientError("down", "connect_failed")
        return recorder(**kwargs)

    monkeypatch.setattr(email_client, "send_email", send)
    pnid = _number(whatsapp_number, second_restaurant)
    FakeGemini(monkeypatch, _args(customer="WA Budget"))

    process_incoming_message(pnid, _message())

    assert attempts == [first, first, second]               # 1 retry for `first`, then budget spent
    assert no_wait == [2.0]
    assert [e["to"] for e in outbox.staff()] == [second]
    assert _markers(db, _booking(db, second_restaurant, "WA Budget").id) == 1


def test_one_recipients_failures_do_not_block_another(
    client, monkeypatch, db, second_restaurant, whatsapp_number, outbox, wa_replies, no_wait
):
    flaky = _staff(second_restaurant, "owner")
    broken = _staff(second_restaurant, "front_desk")
    recorder, calls = email_client.send_email, []

    def send(**kwargs):
        if kwargs["log_label"].startswith("staff_booking"):
            calls.append(kwargs["to_email"])
            if kwargs["to_email"] == broken:
                raise email_client.EmailPermanentError("rejected", "http_422")
            if kwargs["to_email"] == flaky and calls.count(flaky) == 1:
                raise email_client.EmailUncertainError("503", "http_503")
        return recorder(**kwargs)

    monkeypatch.setattr(email_client, "send_email", send)
    pnid = _number(whatsapp_number, second_restaurant)
    FakeGemini(monkeypatch, _args(customer="WA Mixed"))
    process_incoming_message(pnid, _message())
    assert calls.count(flaky) == 2 and calls.count(broken) == 1
    assert [e["to"] for e in outbox.staff()] == [flaky]


def test_widget_bookings_use_the_same_bounded_retry(
    client, monkeypatch, admin_headers, db, second_restaurant, outbox, no_wait
):
    owner = _staff(second_restaurant, "owner")
    attempts = _failing_staff_sends(monkeypatch, outbox, [email_client.EmailTransientError("rate", "rate_limited")])
    FakeGemini(monkeypatch, _args(customer="Widget Retry"))
    key = t8._widget_key(client, admin_headers, second_restaurant)
    assert client.post(f"/widget/{key}/chat", json={"message": "Book"}).status_code == 200
    assert len(attempts) == 2 and no_wait == [2.0]
    assert [e["to"] for e in outbox.staff()] == [owner] and len(outbox.customer()) == 1


# --- Policy left unchanged ---------------------------------------------------------

def test_whatsapp_follows_the_restaurants_online_booking_switch(
    client, monkeypatch, admin_headers, db, second_restaurant, whatsapp_number, outbox, wa_replies
):
    """Task 10: the restaurant's online-booking switch now covers WhatsApp
    too — switched off, nothing is booked and nobody is notified (full
    cross-channel coverage in tests/test_unified_booking_control.py)."""
    _staff(second_restaurant, "owner")
    t8._widget_key(client, admin_headers, second_restaurant, booking_enabled=False)
    pnid = _number(whatsapp_number, second_restaurant)
    FakeGemini(monkeypatch, _args(customer="WA Switch Off"), final_text="Sorry, I can't book here.")
    process_incoming_message(pnid, _message())
    assert _booking(db, second_restaurant, "WA Switch Off") is None
    assert outbox == [] and len(wa_replies) == 1


def test_email_not_configured_sends_nothing_and_never_retries(
    client, monkeypatch, db, second_restaurant, whatsapp_number, outbox, wa_replies, no_wait
):
    _staff(second_restaurant, "owner")
    monkeypatch.setattr(config, "RESEND_API_KEY", "")
    pnid = _number(whatsapp_number, second_restaurant)
    FakeGemini(monkeypatch, _args(customer="WA No Email"))
    process_incoming_message(pnid, _message())
    assert _booking(db, second_restaurant, "WA No Email") is not None
    assert outbox == [] and no_wait == []


def test_whatsapp_notification_logs_no_customer_details(
    client, monkeypatch, second_restaurant, whatsapp_number, outbox, wa_replies, no_wait, caplog
):
    owner = _staff(second_restaurant, "owner")
    _failing_staff_sends(monkeypatch, outbox, [email_client.EmailTransientError("down", "connect_failed")])
    pnid = _number(whatsapp_number, second_restaurant)
    FakeGemini(monkeypatch, _args(customer="Hidden Name", email="hidden@example.com", phone="07700 111222"))
    with caplog.at_level(logging.DEBUG):
        process_incoming_message(pnid, _message())
    assert len(outbox.staff()) == 1
    for secret in ("Hidden Name", "hidden@example.com", "07700 111222", owner):
        assert secret not in caplog.text
