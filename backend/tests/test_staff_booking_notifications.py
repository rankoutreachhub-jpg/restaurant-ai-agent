"""
Receptionist Task 8 — staff notification for new online bookings.

The real notification tasks and email templates run; only
email_client.send_email (the final network send) is replaced by a
recorder, so no real email is ever sent. Gemini is a fake.
"""

import itertools
import logging
from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from app import booking_notifications, config, email_client, llm, models, schemas, staff_booking_notifications as sbn
from app.booking import create_booking
from app.database import SessionLocal
from app.routers import widget as widget_router
from phase1_support import create_password_user, unique_email

import test_whatsapp_booking as wa

PASSWORD = "staff booking passphrase"
_counter = itertools.count()


def _day():
    return date.today() + timedelta(days=10 + next(_counter) % 200)


def _args(day=None, customer="Booking Customer", email="customer@example.com", phone="07700 900111", **extra):
    args = {"customer_name": customer, "phone": phone, "email": email,
            "booking_date": (day or _day()).isoformat(), "booking_time": "13:00", "party_size": 4}
    args.update(extra)
    return args


class FakeGemini:
    def __init__(self, monkeypatch, booking_args=None, final_text="You're booked in!", fail_second=False):
        self.n, self.tool_results = 0, []
        self.booking_args, self.final_text, self.fail_second = booking_args, final_text, fail_second
        monkeypatch.setattr(llm.client.models, "generate_content", self)

    def __call__(self, model, contents, config):
        self.n += 1
        if self.n == 1 and self.booking_args is not None:
            call = SimpleNamespace(name=llm.BOOKING_TOOL_NAME, args=self.booking_args)
            return SimpleNamespace(text=None, function_calls=[call],
                                   candidates=[SimpleNamespace(content=SimpleNamespace(role="model", parts=[]))])
        if self.fail_second:
            raise RuntimeError("simulated Gemini failure")
        part = contents[-1].parts[0]
        if getattr(part, "function_response", None) is not None:
            self.tool_results.append(dict(part.function_response.response))
        return SimpleNamespace(text=self.final_text, function_calls=[],
                               candidates=[SimpleNamespace(content=SimpleNamespace(role="model", parts=[]))])


class Outbox(list):
    def staff(self):
        return [e for e in self if e["log_label"].startswith("staff_booking")]

    def customer(self):
        return [e for e in self if e["log_label"].startswith("booking_id=")]


@pytest.fixture()
def outbox(monkeypatch):
    monkeypatch.setattr(config, "RESEND_API_KEY", "re_test_0000000000000000000000")
    monkeypatch.setattr(config, "EMAIL_FROM", "bookings@example.test")
    sent = Outbox()

    def fake_send_email(*, to_email, subject, text, log_label, idempotency_key=None):
        sent.append({"to": to_email, "subject": subject, "text": text, "log_label": log_label,
                     "key": idempotency_key})
        return "msg_test"

    monkeypatch.setattr(email_client, "send_email", fake_send_email)
    return sent


def _staff(restaurant_id, role="owner", **kwargs):
    db = SessionLocal()
    try:
        email = unique_email(role)
        create_password_user(db, email, PASSWORD, restaurant_roles=[(restaurant_id, role)], **kwargs)
        return email
    finally:
        db.close()


def _widget_key(client, admin_headers, restaurant_id, booking_enabled=True):
    r = client.post(f"/admin/restaurant/{restaurant_id}/widget-config",
                    json={"is_active": True, "booking_enabled": booking_enabled}, headers=admin_headers)
    assert r.status_code == 201, r.text
    return r.json()["widget_key"]


def _book_via_widget(client, key, message="Table for 4 please"):
    return client.post(f"/widget/{key}/chat", json={"message": message})


def _new_restaurant(client, admin_headers, name="Second Kitchen"):
    r = client.post("/admin/platform/restaurants", headers=admin_headers,
                    json={"name": name, "address": "9 Z St", "phone": "0900", "email": "z@example.com"})
    assert r.status_code in (200, 201), r.text
    rid = r.json()["restaurant"]["id"]
    db = SessionLocal()
    for day in ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"):
        db.add(models.OpeningHours(restaurant_id=rid, day_of_week=day, open_time="12:00",
                                   close_time="22:00", is_closed=False))
    db.commit()
    db.close()
    return rid


def _booking(db, restaurant_id, customer):
    db.expire_all()
    return db.query(models.Booking).filter_by(restaurant_id=restaurant_id, customer_name=customer).one_or_none()


def _markers(db, booking_id):
    db.expire_all()
    return db.query(models.AuditEvent).filter_by(action=sbn.NOTIFIED_ACTION, details=sbn._marker(booking_id)).count()


# 1, 8, 11 — success via the website widget; customer confirmation unchanged

def test_widget_booking_notifies_staff_with_full_details_and_confirms_the_customer(
    client, monkeypatch, admin_headers, second_restaurant, db, outbox
):
    owner = _staff(second_restaurant, "owner")
    key = _widget_key(client, admin_headers, second_restaurant)
    day = _day()
    FakeGemini(monkeypatch, _args(day, customer="Ada Lovelace", email="ada@example.com", phone="07700 900222"))

    response = _book_via_widget(client, key)

    assert response.status_code == 200 and response.json()["reply"] == "You're booked in!"
    booking = _booking(db, second_restaurant, "Ada Lovelace")
    restaurant = db.get(models.Restaurant, second_restaurant)
    [staff] = outbox.staff()
    assert staff["to"] == owner
    assert staff["subject"] == f"New booking at {restaurant.name}: {day.isoformat()} 13:00, party of 4"
    text = staff["text"]
    for expected in (f"made at {restaurant.name} through the website widget",
                     f"Booking reference: #{booking.id}", "Customer: Ada Lovelace",
                     f"Date: {day.isoformat()} ({day.strftime('%A')})", "Time: 13:00", "Party size: 4",
                     "Phone: 07700 900222", "Email: ada@example.com"):
        assert expected in text, expected
    assert staff["key"] == sbn.notification_idempotency_key(booking, owner)
    assert "Ada" not in staff["subject"]                       # no customer name in the subject line
    # The customer's own confirmation is exactly the existing one.
    [customer] = outbox.customer()
    assert customer["to"] == "ada@example.com"
    assert customer["subject"] == f"Booking confirmed at {restaurant.name}"
    assert customer["text"].startswith("Hi Ada Lovelace,") and f"#{booking.id}" in customer["text"]
    db.expire_all()
    assert db.get(models.Booking, booking.id).confirmation_sent_at is not None
    assert _markers(db, booking.id) == 1


def test_demo_chat_booking_notifies_staff(client, monkeypatch, second_restaurant, db, outbox):
    monkeypatch.setattr(config, "DEMO_CHAT_RESTAURANT_ID", second_restaurant)
    manager = _staff(second_restaurant, "manager")
    FakeGemini(monkeypatch, _args(customer="Chat Booker"))

    assert client.post("/chat", json={"message": "Book a table"}).status_code == 200

    [staff] = outbox.staff()
    assert staff["to"] == manager and "through the website chat" in staff["text"]
    assert len(outbox.customer()) == 1


# 9 — multiple recipients; 4/5 — only the right restaurant's eligible staff

def test_every_eligible_staff_member_of_this_restaurant_gets_exactly_one(
    client, monkeypatch, admin_headers, second_restaurant, db, outbox
):
    wanted = {_staff(second_restaurant, "owner"), _staff(second_restaurant, "manager"),
              _staff(second_restaurant, "front_desk")}
    for role in ("kitchen_staff", "waiter", "accountant"):
        _staff(second_restaurant, role)                      # no bookings.manage
    _staff(second_restaurant, "owner", is_active=False)      # deactivated
    other = _new_restaurant(client, admin_headers)
    other_owner = _staff(other, "owner")                     # another restaurant
    support = unique_email("support")
    db_ = SessionLocal()
    create_password_user(db_, support, PASSWORD, platform_role="support_admin")
    db_.close()
    key = _widget_key(client, admin_headers, second_restaurant)
    FakeGemini(monkeypatch, _args(customer="Many Staff"))

    assert _book_via_widget(client, key).status_code == 200

    staff = outbox.staff()
    assert {e["to"] for e in staff} == wanted and len(staff) == 3
    assert len({e["key"] for e in staff}) == 3
    assert other_owner not in {e["to"] for e in outbox} and support not in {e["to"] for e in outbox}


def test_a_booking_at_another_restaurant_never_reaches_these_staff(
    client, monkeypatch, admin_headers, second_restaurant, db, outbox
):
    mine = _staff(second_restaurant, "owner")
    other = _new_restaurant(client, admin_headers, "Neighbour Diner")
    theirs = _staff(other, "owner")
    FakeGemini(monkeypatch, _args(customer="Neighbour Guest"))

    assert _book_via_widget(client, _widget_key(client, admin_headers, other)).status_code == 200

    staff = outbox.staff()
    assert [e["to"] for e in staff] == [theirs]
    assert "Neighbour Diner" in staff[0]["text"]
    assert mine not in {e["to"] for e in outbox}


def test_recipients_are_de_duplicated(monkeypatch, db):
    monkeypatch.setattr(sbn, "verified_staff_recipients",
                        lambda db_, rid, permission: ["a@example.com", "A@Example.com ", "b@example.com"])
    assert sbn.booking_staff_recipients(db, 1) == ["a@example.com", "b@example.com"]


# 10 — no eligible staff

def test_no_eligible_staff_means_no_staff_email_and_the_booking_stands(
    client, monkeypatch, admin_headers, second_restaurant, db, outbox
):
    _staff(second_restaurant, "waiter")
    key = _widget_key(client, admin_headers, second_restaurant)
    FakeGemini(monkeypatch, _args(customer="Nobody Told"))

    assert _book_via_widget(client, key).status_code == 200

    booking = _booking(db, second_restaurant, "Nobody Told")
    assert booking is not None and booking.status == "confirmed"
    assert outbox.staff() == [] and len(outbox.customer()) == 1
    assert _markers(db, booking.id) == 0


def test_email_not_configured_sends_nothing(client, monkeypatch, admin_headers, second_restaurant, db, outbox):
    _staff(second_restaurant, "owner")
    monkeypatch.setattr(config, "RESEND_API_KEY", "")
    FakeGemini(monkeypatch, _args(customer="No Email Setup"))
    assert _book_via_widget(client, _widget_key(client, admin_headers, second_restaurant)).status_code == 200
    booking = _booking(db, second_restaurant, "No Email Setup")
    assert booking is not None and outbox == [] and _markers(db, booking.id) == 0


# 2, 3 — failed or unsaved bookings notify nobody

@pytest.mark.parametrize("overrides", [
    {"booking_time": "03:00"},                    # closed
    {"party_size": 500},                          # invalid size
    {"email": "not-an-email"},                    # invalid contact
    {"booking_date": (date.today() - timedelta(days=2)).isoformat()},   # past
])
def test_failed_or_invalid_bookings_notify_nobody(
    client, monkeypatch, admin_headers, second_restaurant, db, outbox, overrides
):
    _staff(second_restaurant, "owner")
    key = _widget_key(client, admin_headers, second_restaurant)
    gemini = FakeGemini(monkeypatch, _args(customer="Should Fail", **overrides), final_text="Sorry.")
    assert _book_via_widget(client, key).status_code == 200
    assert gemini.tool_results[0]["status"] == "rejected"
    assert _booking(db, second_restaurant, "Should Fail") is None
    assert outbox == []


def test_conversation_without_a_booking_notifies_nobody(client, monkeypatch, admin_headers, second_restaurant, outbox):
    _staff(second_restaurant, "owner")
    FakeGemini(monkeypatch, None, final_text="We open at noon.")
    assert _book_via_widget(client, _widget_key(client, admin_headers, second_restaurant), "When do you open?").status_code == 200
    assert outbox == []


def test_reply_failure_after_a_saved_booking_still_notifies_staff(client, monkeypatch, admin_headers,
                                                                  second_restaurant, db, outbox):
    """Receptionist Task 17: the booking stands, so staff are told about it on
    the website channels too -- as WhatsApp already did (Task 9) -- and the
    customer gets a truthful reply and their confirmation."""
    owner = _staff(second_restaurant, "owner")
    FakeGemini(monkeypatch, _args(customer="Errored Turn"), fail_second=True)
    response = _book_via_widget(client, _widget_key(client, admin_headers, second_restaurant))
    assert response.status_code == 200 and "Your table is booked" in response.json()["reply"]
    assert _booking(db, second_restaurant, "Errored Turn") is not None
    assert [e["to"] for e in outbox.staff()] == [owner]


def test_task_skips_missing_and_cancelled_bookings(db, second_restaurant, outbox):
    _staff(second_restaurant, "owner")
    sbn.send_staff_booking_notification_task(987654321, "widget")
    restaurant = db.get(models.Restaurant, second_restaurant)
    booking = create_booking(db, restaurant, schemas.BookingCreate(
        customer_name="Cancelled Guest", phone="0700 1", email="c@example.com",
        booking_date=_day(), booking_time="13:00", party_size=2))
    booking.status = "cancelled"
    db.commit()
    sbn.send_staff_booking_notification_task(booking.id, "widget")
    assert outbox == []


# 6 — duplicates

def test_rerunning_the_task_sends_nothing_more(client, monkeypatch, admin_headers, second_restaurant, db, outbox):
    _staff(second_restaurant, "owner")
    FakeGemini(monkeypatch, _args(customer="Once Only"))
    assert _book_via_widget(client, _widget_key(client, admin_headers, second_restaurant)).status_code == 200
    booking = _booking(db, second_restaurant, "Once Only")
    for _ in range(3):
        sbn.send_staff_booking_notification_task(booking.id, "widget")
    assert len(outbox.staff()) == 1 and _markers(db, booking.id) == 1


def test_same_booking_reported_twice_in_one_request_is_notified_once(
    client, monkeypatch, admin_headers, second_restaurant, db, outbox
):
    _staff(second_restaurant, "owner")
    original = widget_router.make_booking_tool_handler

    def duplicating(db_, restaurant, flag, confirmed_ids):
        handler = original(db_, restaurant, flag, confirmed_ids)

        def wrapped(args):
            result = handler(args)
            if result.get("status") == "confirmed":
                confirmed_ids.append(result["booking_id"])
            return result
        return wrapped

    monkeypatch.setattr(widget_router, "make_booking_tool_handler", duplicating)
    FakeGemini(monkeypatch, _args(customer="Reported Twice"))
    assert _book_via_widget(client, _widget_key(client, admin_headers, second_restaurant)).status_code == 200
    assert len(outbox.staff()) == 1 and len(outbox.customer()) == 1


def test_replayed_request_creates_no_second_booking_or_notification(
    client, monkeypatch, admin_headers, second_restaurant, db, outbox
):
    _staff(second_restaurant, "owner")
    key = _widget_key(client, admin_headers, second_restaurant)
    args = _args(customer="Replay Guest")
    FakeGemini(monkeypatch, args)
    assert _book_via_widget(client, key).status_code == 200
    FakeGemini(monkeypatch, args, final_text="You already have that booking.")
    assert _book_via_widget(client, key).status_code == 200
    assert len(outbox.staff()) == 1


def test_racing_attempts_share_one_key_per_recipient(client, monkeypatch, admin_headers, second_restaurant, db, outbox):
    """Two attempts that both pass the 'already notified' check (a race)
    carry the same per-recipient Idempotency-Key, so the provider
    delivers once. Different bookings get different keys."""
    owner = _staff(second_restaurant, "owner")
    key = _widget_key(client, admin_headers, second_restaurant)
    FakeGemini(monkeypatch, _args(customer="Race One"))
    _book_via_widget(client, key)
    FakeGemini(monkeypatch, _args(customer="Race Two"))
    _book_via_widget(client, key)
    first = _booking(db, second_restaurant, "Race One")
    db.query(models.AuditEvent).filter_by(details=sbn._marker(first.id)).delete()   # simulate the race
    db.commit()
    sbn.send_staff_booking_notification_task(first.id, "widget")
    keys = [e["key"] for e in outbox.staff()]
    assert keys[0] == keys[2] != keys[1]
    assert all(e["to"] == owner for e in outbox.staff())


# 7 — delivery failures never touch the booking, and don't block each other

@pytest.mark.parametrize("error", [email_client.EmailSendError("provider down"), RuntimeError("bug")])
def test_staff_email_failure_keeps_the_booking_and_the_customer_confirmation(
    client, monkeypatch, admin_headers, second_restaurant, db, outbox, error
):
    _staff(second_restaurant, "owner")
    recorder = email_client.send_email

    def failing_for_staff(**kwargs):
        if kwargs["log_label"].startswith("staff_booking"):
            raise error
        return recorder(**kwargs)

    monkeypatch.setattr(email_client, "send_email", failing_for_staff)
    FakeGemini(monkeypatch, _args(customer="Staff Mail Down"))

    response = _book_via_widget(client, _widget_key(client, admin_headers, second_restaurant))

    assert response.status_code == 200 and response.json()["reply"] == "You're booked in!"
    booking = _booking(db, second_restaurant, "Staff Mail Down")
    assert booking.status == "confirmed"
    assert len(outbox.customer()) == 1 and outbox.staff() == []
    assert _markers(db, booking.id) == 0                     # never recorded as notified


def test_customer_email_failure_does_not_stop_the_staff_notification(
    client, monkeypatch, admin_headers, second_restaurant, db, outbox
):
    owner = _staff(second_restaurant, "owner")
    recorder = email_client.send_email

    def failing_for_customer(**kwargs):
        if kwargs["log_label"].startswith("booking_id="):
            raise email_client.EmailSendError("customer mailbox rejected")
        return recorder(**kwargs)

    monkeypatch.setattr(email_client, "send_email", failing_for_customer)
    FakeGemini(monkeypatch, _args(customer="Customer Mail Down"))

    assert _book_via_widget(client, _widget_key(client, admin_headers, second_restaurant)).status_code == 200
    booking = _booking(db, second_restaurant, "Customer Mail Down")
    assert booking.confirmation_sent_at is None
    assert [e["to"] for e in outbox.staff()] == [owner]


def test_one_failing_recipient_does_not_block_the_others(
    client, monkeypatch, admin_headers, second_restaurant, db, outbox
):
    bad = _staff(second_restaurant, "owner")
    good = _staff(second_restaurant, "front_desk")
    recorder = email_client.send_email

    def flaky(**kwargs):
        if kwargs["to_email"] == bad:
            raise RuntimeError("bounce")
        return recorder(**kwargs)

    monkeypatch.setattr(email_client, "send_email", flaky)
    FakeGemini(monkeypatch, _args(customer="Partial Delivery"))
    _book_via_widget(client, _widget_key(client, admin_headers, second_restaurant))
    assert [e["to"] for e in outbox.staff()] == [good]
    assert _markers(db, _booking(db, second_restaurant, "Partial Delivery").id) == 1


def test_the_task_never_raises_even_on_an_unexpected_error(monkeypatch):
    session = SessionLocal()

    def broken_get(*args, **kwargs):
        raise RuntimeError("unexpected database error")

    monkeypatch.setattr(session, "get", broken_get)
    monkeypatch.setattr(sbn, "SessionLocal", lambda: session)
    sbn.send_staff_booking_notification_task(1, "widget")          # must not raise
    booking_notifications.send_confirmation_email_task(987654321)    # the existing task's guarantee too


# 12 — booking-disabled restrictions intact

def test_booking_disabled_widget_books_nothing_and_notifies_nobody(
    client, monkeypatch, admin_headers, second_restaurant, db, outbox
):
    _staff(second_restaurant, "owner")
    key = _widget_key(client, admin_headers, second_restaurant, booking_enabled=False)
    gemini = FakeGemini(monkeypatch, _args(customer="Disabled Guest"), final_text="I can't book here.")
    assert _book_via_widget(client, key).status_code == 200
    assert gemini.tool_results[0]["status"] == "rejected"
    assert _booking(db, second_restaurant, "Disabled Guest") is None
    assert outbox == []


# Channels this task deliberately does not cover

def test_whatsapp_bookings_notify_staff_but_still_send_no_customer_email(client, monkeypatch, db, second_restaurant,
                                                                          whatsapp_number, outbox):
    """Task 9 added WhatsApp staff notifications (see
    tests/test_whatsapp_staff_notifications.py); the customer still gets
    no email on WhatsApp, exactly as before."""
    owner = _staff(second_restaurant, "owner")
    # Its own WhatsApp number id: the fixture's default id is used by other tests for restaurant 1.
    phone_number_id = whatsapp_number(second_restaurant, phone_number_id="1000000000088001",
                                      display_phone_number="+15550008801")
    day = _day()
    wa._stub_tool_round_trip(monkeypatch, _args(day, customer="WhatsApp Guest"), "You're booked in!")
    sent = wa._stub_send_ok(monkeypatch)

    wa.process_incoming_message(phone_number_id, wa._text_message("wamid.staffnotify.1", "447911300001", "Book"))

    assert _booking(db, second_restaurant, "WhatsApp Guest") is not None
    assert len(sent) == 1                                   # the WhatsApp reply, as before
    assert outbox.customer() == []                          # no customer email (unchanged)
    assert [e["to"] for e in outbox.staff()] == [owner]     # staff notified (Task 9)


def test_admin_created_bookings_still_confirm_the_customer_only(client, admin_headers, second_restaurant, db, outbox):
    _staff(second_restaurant, "owner")
    r = client.post(f"/admin/restaurant/{second_restaurant}/bookings", headers=admin_headers, json={
        "customer_name": "Walk In", "phone": "0700 2", "email": "walkin@example.com",
        "booking_date": _day().isoformat(), "booking_time": "13:00", "party_size": 2})
    assert r.status_code in (200, 201), r.text
    assert len(outbox.customer()) == 1 and outbox.staff() == []


# Content safety and privacy

def test_notes_are_not_copied_and_names_stay_on_one_line(client, monkeypatch, admin_headers, second_restaurant, outbox):
    _staff(second_restaurant, "owner")
    FakeGemini(monkeypatch, _args(customer="Eve\r\nBcc: attacker@example.com", notes="Severe nut allergy, card 4111"))
    _book_via_widget(client, _widget_key(client, admin_headers, second_restaurant))
    [staff] = outbox.staff()
    assert "Customer: Eve Bcc: attacker@example.com" in staff["text"]
    assert "\r" not in staff["text"] and "nut allergy" not in staff["text"] and "4111" not in staff["text"]
    assert "Special request: yes — see the booking in your dashboard." in staff["text"]


def test_logs_contain_no_customer_details(client, monkeypatch, admin_headers, second_restaurant, outbox, caplog):
    owner = _staff(second_restaurant, "owner")
    FakeGemini(monkeypatch, _args(customer="Private Person", email="private@example.com", phone="07700 999888"))
    with caplog.at_level(logging.DEBUG):
        _book_via_widget(client, _widget_key(client, admin_headers, second_restaurant))
    assert len(outbox.staff()) == 1
    for secret in ("Private Person", "private@example.com", "07700 999888", owner):
        assert secret not in caplog.text
