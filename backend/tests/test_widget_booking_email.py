"""
Receptionist Task 3 — bookings made through the website widget
(POST /widget/{key}/chat) schedule the same customer confirmation email as
the demo chat, using the existing booking_notifications task and
email_client template.

The real task and template run; only email_client.send_email (the final
network send) is replaced, so no real email is ever sent.
"""

import itertools
import re
from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from app import booking_notifications, config, email_client, models
from app import llm as llm_module
from app.routers import widget as widget_router

_SAFE_TIME = "13:00"
_counter = itertools.count()


def _fresh_date() -> date:
    """Tomorrow onwards, cycling within 300 days: always inside the
    365-day booking window. Every test gets its own fresh restaurant
    (open daily 12:00-22:00), so dates only need to differ within a test."""
    return date.today() + timedelta(days=1 + next(_counter) % 300)


def _fake_response(text=None, function_calls=None):
    return SimpleNamespace(text=text, function_calls=function_calls or [],
                           candidates=[SimpleNamespace(content=SimpleNamespace(role="model", parts=[]))])


def _stub_gemini(monkeypatch, booking_args, final_text="You're booked in!"):
    calls = {"n": 0}

    def fake_generate_content(model, contents, config):
        calls["n"] += 1
        if calls["n"] == 1 and booking_args is not None:
            return _fake_response(function_calls=[SimpleNamespace(name="create_booking", args=booking_args)])
        return _fake_response(text=final_text)

    monkeypatch.setattr(llm_module.client.models, "generate_content", fake_generate_content)


def _args(day, **overrides):
    args = {"customer_name": "Widget Customer", "phone": "07700 900777", "email": "widget-customer@example.com",
            "booking_date": day.isoformat(), "booking_time": _SAFE_TIME, "party_size": 4}
    args.update(overrides)
    return {k: v for k, v in args.items() if v is not None}


@pytest.fixture()
def outbox(monkeypatch):
    """Email configured, final send captured instead of performed."""
    monkeypatch.setattr(config, "RESEND_API_KEY", "re_test_0000000000000000000000")
    monkeypatch.setattr(config, "EMAIL_FROM", "bookings@example.test")
    sent = []

    def fake_send_email(*, to_email, subject, text, log_label, idempotency_key=None):
        sent.append({"to_email": to_email, "subject": subject, "text": text,
                     "log_label": log_label, "idempotency_key": idempotency_key})
        return "msg_test"

    monkeypatch.setattr(email_client, "send_email", fake_send_email)
    return sent


def _widget_key(client, admin_headers, restaurant_id, **fields):
    fields.setdefault("is_active", True)
    response = client.post(f"/admin/restaurant/{restaurant_id}/widget-config", json=fields, headers=admin_headers)
    assert response.status_code == 201, response.text
    return response.json()["widget_key"]


def _book(client, key):
    return client.post(f"/widget/{key}/chat", json={"message": "Book me a table"})


def _bookings(db, restaurant_id, day):
    db.expire_all()
    return db.query(models.Booking).filter_by(restaurant_id=restaurant_id, booking_date=day).all()


# --- Successful booking ---

def test_successful_widget_booking_sends_one_accurate_confirmation(
    client, monkeypatch, admin_headers, second_restaurant, db, outbox
):
    key = _widget_key(client, admin_headers, second_restaurant)
    day = _fresh_date()
    _stub_gemini(monkeypatch, _args(day))

    response = _book(client, key)

    assert response.status_code == 200 and response.json() == {"reply": "You're booked in!"}
    [booking] = _bookings(db, second_restaurant, day)
    restaurant = db.get(models.Restaurant, second_restaurant)
    assert len(outbox) == 1
    email = outbox[0]
    assert email["to_email"] == "widget-customer@example.com"
    assert email["subject"] == f"Booking confirmed at {restaurant.name}"
    text = email["text"]
    assert text.startswith("Hi Widget Customer,")
    assert f"Your table booking at {restaurant.name} is confirmed" in text
    assert f"Date: {day.isoformat()}" in text
    assert "Time: 13:00" in text
    assert "Party size: 4" in text
    assert f"Booking reference: #{booking.id}" in text
    assert booking.confirmation_sent_at is not None


def test_email_goes_to_the_booking_restaurant_only(
    client, monkeypatch, admin_headers, second_restaurant, db, outbox
):
    """Tenant isolation: the email names the widget's own restaurant, and
    the booking exists only there."""
    other = db.get(models.Restaurant, 1)
    key = _widget_key(client, admin_headers, second_restaurant)
    day = _fresh_date()
    _stub_gemini(monkeypatch, _args(day, customer_name="Isolation Customer"))

    assert _book(client, key).status_code == 200

    assert len(_bookings(db, second_restaurant, day)) == 1
    assert _bookings(db, 1, day) == []
    assert len(outbox) == 1
    assert other.name not in outbox[0]["subject"]
    assert db.get(models.Restaurant, second_restaurant).name in outbox[0]["subject"]


# --- Missing / invalid email, failed booking ---

@pytest.mark.parametrize("bad_email", [None, "", "not-an-email", "two@@example.com", "a@b c.com"])
def test_missing_or_invalid_email_creates_no_booking_and_sends_nothing(
    client, monkeypatch, admin_headers, second_restaurant, db, outbox, bad_email
):
    key = _widget_key(client, admin_headers, second_restaurant)
    day = _fresh_date()
    _stub_gemini(monkeypatch, _args(day, email=bad_email), final_text="I need a valid email address.")

    response = _book(client, key)

    assert response.status_code == 200
    assert _bookings(db, second_restaurant, day) == []
    assert outbox == []


@pytest.mark.parametrize("failure", ["closed_time", "over_capacity", "past_date", "party_too_large"])
def test_failed_booking_sends_nothing(client, monkeypatch, admin_headers, second_restaurant, db, outbox, failure):
    key = _widget_key(client, admin_headers, second_restaurant)
    day = _fresh_date()
    overrides = {
        "closed_time": {"booking_time": "03:00"},
        "over_capacity": {"party_size": 20},  # seating_capacity is 30; book 20 first, then 20 more
        "past_date": {"booking_date": (date.today() - timedelta(days=3)).isoformat()},
        "party_too_large": {"party_size": 500},
    }[failure]
    if failure == "over_capacity":
        _stub_gemini(monkeypatch, _args(day, party_size=20, email="first-party@example.com", phone="07700 900001"))
        assert _book(client, key).status_code == 200
        outbox.clear()
    _stub_gemini(monkeypatch, _args(day, **overrides), final_text="Sorry, that's not available.")

    response = _book(client, key)

    assert response.status_code == 200
    assert not [b for b in _bookings(db, second_restaurant, day) if b.email == "widget-customer@example.com"]
    assert outbox == []


def test_booking_disabled_widget_sends_nothing(client, monkeypatch, admin_headers, second_restaurant, db, outbox):
    key = _widget_key(client, admin_headers, second_restaurant, booking_enabled=False)
    day = _fresh_date()
    _stub_gemini(monkeypatch, _args(day))
    assert _book(client, key).status_code == 200
    assert _bookings(db, second_restaurant, day) == [] and outbox == []


def test_plain_conversation_without_booking_sends_nothing(client, monkeypatch, admin_headers, second_restaurant, outbox):
    key = _widget_key(client, admin_headers, second_restaurant)
    _stub_gemini(monkeypatch, None, final_text="We open at noon.")
    assert _book(client, key).status_code == 200
    assert outbox == []


# --- Email delivery / scheduling failures never undo or misreport the booking ---

@pytest.mark.parametrize("error", [
    email_client.EmailSendError("simulated provider failure"),
    RuntimeError("simulated unexpected bug"),
])
def test_email_failure_keeps_the_booking_and_the_success_reply(
    client, monkeypatch, admin_headers, second_restaurant, db, outbox, error
):
    def failing_send(**kwargs):
        raise error

    monkeypatch.setattr(email_client, "send_email", failing_send)
    key = _widget_key(client, admin_headers, second_restaurant)
    day = _fresh_date()
    _stub_gemini(monkeypatch, _args(day))

    response = _book(client, key)

    assert response.status_code == 200 and response.json() == {"reply": "You're booked in!"}
    [booking] = _bookings(db, second_restaurant, day)
    assert booking.status == "confirmed"
    assert booking.confirmation_sent_at is None   # not marked sent, so it is not falsely recorded


def test_email_not_configured_keeps_the_booking(client, monkeypatch, admin_headers, second_restaurant, db, outbox):
    monkeypatch.setattr(config, "RESEND_API_KEY", "")
    key = _widget_key(client, admin_headers, second_restaurant)
    day = _fresh_date()
    _stub_gemini(monkeypatch, _args(day))

    assert _book(client, key).status_code == 200
    assert len(_bookings(db, second_restaurant, day)) == 1
    assert outbox == []


def test_reply_failure_after_booking_still_sends_the_confirmation(client, monkeypatch, admin_headers, second_restaurant,
                                                                   db, outbox):
    """Receptionist Task 17: a turn that SAVED a booking before the AI failed now tells the customer
    and sends the confirmation email exactly as on success (once)."""
    key = _widget_key(client, admin_headers, second_restaurant)
    day = _fresh_date()
    calls = {"n": 0}

    def fake_generate_content(model, contents, config):
        calls["n"] += 1
        if calls["n"] == 1:
            return _fake_response(function_calls=[SimpleNamespace(name="create_booking", args=_args(day))])
        raise RuntimeError("simulated upstream failure")

    monkeypatch.setattr(llm_module.client.models, "generate_content", fake_generate_content)
    response = _book(client, key)
    assert response.status_code == 200 and "Your table is booked" in response.json()["reply"]
    [booking] = _bookings(db, second_restaurant, day)
    confirmations = [e for e in outbox if e["to_email"] == booking.email]
    assert len(confirmations) == 1


# --- Duplicate processing ---

def test_same_booking_id_reported_twice_is_scheduled_once(
    client, monkeypatch, admin_headers, second_restaurant, db, outbox
):
    original = widget_router.make_booking_tool_handler

    def duplicating(db_, restaurant, flag, confirmed_ids):
        handler = original(db_, restaurant, flag, confirmed_ids)

        def wrapped(args):
            result = handler(args)
            if result.get("status") == "confirmed":
                confirmed_ids.append(result["booking_id"])   # same tool result seen twice
            return result
        return wrapped

    monkeypatch.setattr(widget_router, "make_booking_tool_handler", duplicating)
    scheduled = []
    real_task = widget_router.send_confirmation_email_task
    monkeypatch.setattr(widget_router, "send_confirmation_email_task",
                        lambda booking_id: (scheduled.append(booking_id), real_task(booking_id)))
    key = _widget_key(client, admin_headers, second_restaurant)
    day = _fresh_date()
    _stub_gemini(monkeypatch, _args(day))

    assert _book(client, key).status_code == 200
    [booking] = _bookings(db, second_restaurant, day)
    assert scheduled == [booking.id]
    assert len(outbox) == 1


def test_rerunning_the_task_for_a_sent_booking_sends_nothing(
    client, monkeypatch, admin_headers, second_restaurant, db, outbox
):
    key = _widget_key(client, admin_headers, second_restaurant)
    day = _fresh_date()
    _stub_gemini(monkeypatch, _args(day))
    assert _book(client, key).status_code == 200
    [booking] = _bookings(db, second_restaurant, day)

    booking_notifications.send_confirmation_email_task(booking.id)
    booking_notifications.send_confirmation_email_task(booking.id)

    assert len(outbox) == 1


def test_replayed_widget_request_creates_no_second_booking_or_email(
    client, monkeypatch, admin_headers, second_restaurant, db, outbox
):
    key = _widget_key(client, admin_headers, second_restaurant)
    day = _fresh_date()
    _stub_gemini(monkeypatch, _args(day))
    assert _book(client, key).status_code == 200
    _stub_gemini(monkeypatch, _args(day), final_text="You already have that booking.")
    assert _book(client, key).status_code == 200

    assert len(_bookings(db, second_restaurant, day)) == 1
    assert len(outbox) == 1


def test_racing_attempts_share_one_idempotency_key_per_booking(
    client, monkeypatch, admin_headers, second_restaurant, db, outbox
):
    """If two attempts both get past confirmation_sent_at (a race), they
    carry the same Idempotency-Key, so the provider delivers one email.
    Different bookings get different keys; no customer data in the key."""
    key = _widget_key(client, admin_headers, second_restaurant)
    day1, day2 = _fresh_date(), _fresh_date()
    _stub_gemini(monkeypatch, _args(day1))
    assert _book(client, key).status_code == 200
    _stub_gemini(monkeypatch, _args(day2))
    assert _book(client, key).status_code == 200
    [first] = _bookings(db, second_restaurant, day1)

    first.confirmation_sent_at = None    # simulate the second racer reading before the first committed
    db.commit()
    booking_notifications.send_confirmation_email_task(first.id)

    keys = [e["idempotency_key"] for e in outbox]
    assert len(keys) == 3 and keys[0] == keys[2] and keys[0] != keys[1]
    for k in keys:
        assert re.fullmatch(r"booking-confirmation-[0-9a-f]{48}", k)
        assert "widget-customer" not in k


# --- Privacy ---

def test_customer_name_cannot_inject_headers_or_extra_lines():
    sent = []
    original = email_client.send_email
    email_client.send_email = lambda **kwargs: sent.append(kwargs)
    try:
        email_client.send_booking_confirmation_email(
            to_email="x@example.com", restaurant_name="R", booking_date="2027-01-01",
            booking_time="13:00", party_size=2, booking_id=1,
            customer_name="Eve\r\nBcc: attacker@example.com\n\nFake line",
        )
    finally:
        email_client.send_email = original
    assert sent[0]["subject"] == "Booking confirmed at R"
    first_line = sent[0]["text"].split("\n", 1)[0]
    assert first_line == "Hi Eve Bcc: attacker@example.com Fake line,"
    assert "\r" not in sent[0]["text"]


def test_widget_email_flow_logs_no_customer_details(client, monkeypatch, admin_headers, second_restaurant, outbox):
    from app.logging_config import LOG_FILE

    key = _widget_key(client, admin_headers, second_restaurant)
    day = _fresh_date()
    _stub_gemini(monkeypatch, _args(day, customer_name="Privacy Probe Name", email="privacy-probe@example.com"))
    assert _book(client, key).status_code == 200
    assert len(outbox) == 1
    content = LOG_FILE.read_text(encoding="utf-8")
    assert "privacy-probe@example.com" not in content
    assert "Privacy Probe Name" not in content
