"""
Receptionist Task 10 — one online-booking switch for every AI channel.

The restaurant's `booking_enabled` setting (app/booking_policy.py) now
governs the website widget, the website/demo chat (/chat) AND WhatsApp.
Off: no booking tool, nothing can be booked, the AI says plainly it can't
book here (no internal configuration revealed), nobody is emailed. On:
everything works exactly as before. Information answers, staff handoff,
existing bookings and admin-created bookings are unaffected.

Real channel code runs; Gemini, the WhatsApp Send API and the final email
send are fakes — no real message or email is ever sent.
"""

import itertools
from types import SimpleNamespace

import pytest

from app import booking_policy, config, llm, models, whatsapp_client
from app.whatsapp_processing import process_incoming_message

import test_staff_booking_notifications as t8
import test_whatsapp_booking as wa

outbox = t8.outbox                       # re-exported fixture
_staff, _args, _booking = t8._staff, t8._args, t8._booking

CHANNELS = ["widget", "chat", "whatsapp"]
ORIGINAL_RULE = "4. Table bookings: you CAN take bookings directly in this conversation"
DISABLED_RULE = "4. Table bookings: online booking is NOT available in this conversation"
NOT_AVAILABLE = "Online booking is not available in this conversation. Nothing was booked."
_ids = itertools.count(1)


class Gemini:
    """Records each call's prompt and tools; optionally asks to book first."""

    def __init__(self, monkeypatch, booking_args=None, final_text="Thanks!"):
        self.configs, self.tool_results = [], []
        self.booking_args, self.final_text = booking_args, final_text
        monkeypatch.setattr(llm.client.models, "generate_content", self)

    def __call__(self, model, contents, config):
        self.configs.append(config)
        if len(self.configs) == 1 and self.booking_args is not None:
            call = SimpleNamespace(name=llm.BOOKING_TOOL_NAME, args=self.booking_args)
            return SimpleNamespace(text=None, function_calls=[call],
                                   candidates=[SimpleNamespace(content=SimpleNamespace(role="model", parts=[]))])
        part = contents[-1].parts[0]
        if getattr(part, "function_response", None) is not None:
            self.tool_results.append(dict(part.function_response.response))
        return SimpleNamespace(text=self.final_text, function_calls=[],
                               candidates=[SimpleNamespace(content=SimpleNamespace(role="model", parts=[]))])

    @property
    def prompt(self):
        return self.configs[0].system_instruction

    def declared(self):
        return {d.name for t in (self.configs[0].tools or []) for d in t.function_declarations}


def _set_switch(client, admin_headers, restaurant_id, enabled):
    """Through the real admin endpoint, as an owner would."""
    r = client.post(f"/admin/restaurant/{restaurant_id}/widget-config",
                    json={"is_active": True, "booking_enabled": enabled}, headers=admin_headers)
    assert r.status_code == 201, r.text
    return r.json()["widget_key"]


@pytest.fixture()
def channel_driver(client, monkeypatch, whatsapp_number):
    """send(channel, restaurant_id, widget_key, text) -> the reply text, via the real channel."""
    replies = wa._stub_send_ok(monkeypatch)
    numbers = {}

    def send(channel, restaurant_id, widget_key, text="Table for 4 please"):
        if channel == "widget":
            r = client.post(f"/widget/{widget_key}/chat", json={"message": text})
            assert r.status_code == 200, r.text
            return r.json()["reply"]
        if channel == "chat":
            monkeypatch.setattr(config, "DEMO_CHAT_RESTAURANT_ID", restaurant_id)
            r = client.post("/chat", json={"message": text})
            assert r.status_code == 200, r.text
            return r.json()["reply"]
        if restaurant_id not in numbers:
            n = next(_ids)
            numbers[restaurant_id] = whatsapp_number(restaurant_id, phone_number_id=f"10000000077{n:05d}",
                                                     display_phone_number=f"+1555077{n:04d}")
        before = len(replies)
        process_incoming_message(numbers[restaurant_id],
                                 wa._text_message(f"wamid.task10.{next(_ids)}", f"4479115{next(_ids):05d}", text))
        assert len(replies) == before + 1
        return replies[-1][2]

    return send


# --- The matrix: every channel, switch on and off -------------------------------

@pytest.mark.parametrize("channel", CHANNELS)
def test_switch_off_blocks_booking_and_the_ai_says_so_honestly(
    client, monkeypatch, admin_headers, db, second_restaurant, outbox, channel_driver, channel
):
    owner = _staff(second_restaurant, "owner")
    key = _set_switch(client, admin_headers, second_restaurant, False)
    gemini = Gemini(monkeypatch, _args(customer=f"Off {channel}"), final_text="Sorry, I can't book here.")

    reply = channel_driver(channel, second_restaurant, key)

    assert reply == "Sorry, I can't book here."
    assert DISABLED_RULE in gemini.prompt and ORIGINAL_RULE not in gemini.prompt
    assert llm.BOOKING_TOOL_NAME not in gemini.declared()
    assert gemini.tool_results == [{"status": "rejected", "reason": NOT_AVAILABLE}]
    assert _booking(db, second_restaurant, f"Off {channel}") is None
    assert outbox == [] and owner


@pytest.mark.parametrize("channel", CHANNELS)
def test_switch_on_books_and_notifies_exactly_as_before(
    client, monkeypatch, admin_headers, db, second_restaurant, outbox, channel_driver, channel
):
    owner = _staff(second_restaurant, "owner")
    key = _set_switch(client, admin_headers, second_restaurant, True)
    gemini = Gemini(monkeypatch, _args(customer=f"On {channel}"), final_text="You're booked in!")

    assert channel_driver(channel, second_restaurant, key) == "You're booked in!"

    assert ORIGINAL_RULE in gemini.prompt and llm.BOOKING_TOOL_NAME in gemini.declared()
    assert gemini.tool_results[0]["status"] == "confirmed"
    assert _booking(db, second_restaurant, f"On {channel}") is not None
    assert [e["to"] for e in outbox.staff()] == [owner]
    assert len(outbox.customer()) == (0 if channel == "whatsapp" else 1)   # WhatsApp: no customer email


def test_the_switch_can_be_turned_back_on(client, monkeypatch, admin_headers, db, second_restaurant, outbox,
                                          channel_driver):
    key = _set_switch(client, admin_headers, second_restaurant, False)
    Gemini(monkeypatch, _args(customer="Toggle Guest"))
    channel_driver("whatsapp", second_restaurant, key)
    assert _booking(db, second_restaurant, "Toggle Guest") is None
    _set_switch(client, admin_headers, second_restaurant, True)
    Gemini(monkeypatch, _args(customer="Toggle Guest"))
    channel_driver("whatsapp", second_restaurant, key)
    assert _booking(db, second_restaurant, "Toggle Guest") is not None


# --- Tenant isolation ------------------------------------------------------------

@pytest.mark.parametrize("channel", CHANNELS)
def test_one_restaurants_switch_never_affects_another(
    client, monkeypatch, admin_headers, db, second_restaurant, outbox, channel_driver, channel
):
    other = t8._new_restaurant(client, admin_headers, f"Open Bistro {channel}")
    off_key = _set_switch(client, admin_headers, second_restaurant, False)
    on_key = _set_switch(client, admin_headers, other, True)

    off = Gemini(monkeypatch, _args(customer=f"Iso Off {channel}"))
    channel_driver(channel, second_restaurant, off_key)
    on = Gemini(monkeypatch, _args(customer=f"Iso On {channel}"))
    channel_driver(channel, other, on_key)

    assert llm.BOOKING_TOOL_NAME not in off.declared() and llm.BOOKING_TOOL_NAME in on.declared()
    assert _booking(db, second_restaurant, f"Iso Off {channel}") is None
    assert _booking(db, other, f"Iso On {channel}") is not None
    assert _booking(db, other, f"Iso Off {channel}") is None


# --- What stays the same with the switch off ----------------------------------------

@pytest.mark.parametrize("channel", CHANNELS)
def test_information_answers_keep_the_full_restaurant_data(
    client, monkeypatch, admin_headers, db, second_restaurant, outbox, channel_driver, channel
):
    db.add(models.MenuItem(restaurant_id=second_restaurant, category="Mains", name="Task Ten Pie",
                           price=12.5, description="", dietary_tags=""))
    db.add(models.FAQ(restaurant_id=second_restaurant, question="Do you allow dogs?", answer="Yes, in the bar."))
    db.commit()
    key = _set_switch(client, admin_headers, second_restaurant, False)
    gemini = Gemini(monkeypatch, None, final_text="We open at noon and serve Task Ten Pie.")

    assert channel_driver(channel, second_restaurant, key, "What's on the menu?") == \
        "We open at noon and serve Task Ten Pie."
    for fact in ("Task Ten Pie", "£12.50", "Do you allow dogs?", "OPENING HOURS", "Monday: 12:00 - 22:00",
                 "AVAILABILITY SUMMARY"):
        assert fact in gemini.prompt, fact
    assert outbox == []


@pytest.mark.parametrize("channel", ["widget", "chat"])
def test_staff_handoff_still_works_with_booking_off(
    client, monkeypatch, admin_headers, db, second_restaurant, outbox, channel_driver, channel
):
    owner = _staff(second_restaurant, "owner")
    key = _set_switch(client, admin_headers, second_restaurant, False)
    gemini = Gemini(monkeypatch)
    gemini.booking_args = None

    def handoff_then_reply(model, contents, config):
        gemini.configs.append(config)
        if len(gemini.configs) == 1:
            call = SimpleNamespace(name="request_staff_handoff",
                                   args={"reason": "complaint", "summary": "Wants a manager."})
            return SimpleNamespace(text=None, function_calls=[call],
                                   candidates=[SimpleNamespace(content=SimpleNamespace(role="model", parts=[]))])
        return SimpleNamespace(text="I've let the team know.", function_calls=[],
                               candidates=[SimpleNamespace(content=SimpleNamespace(role="model", parts=[]))])

    monkeypatch.setattr(llm.client.models, "generate_content", handoff_then_reply)
    channel_driver(channel, second_restaurant, key, "I want a manager")

    assert gemini.declared() == {"request_staff_handoff", "check_support_case"}   # Task 13 adds the lookup
    db.expire_all()
    flagged = db.query(models.Conversation).filter_by(restaurant_id=second_restaurant, needs_attention=True).all()
    assert len(flagged) == 1
    assert [e["to"] for e in outbox] == [owner]              # the handoff alert, not a booking email


def test_existing_bookings_are_untouched_and_admin_bookings_still_work(
    client, monkeypatch, admin_headers, db, second_restaurant, outbox, channel_driver
):
    key = _set_switch(client, admin_headers, second_restaurant, True)
    Gemini(monkeypatch, _args(customer="Booked Before"))
    channel_driver("widget", second_restaurant, key)
    before = _booking(db, second_restaurant, "Booked Before")
    snapshot = (before.id, before.status, before.booking_date, before.booking_time, before.party_size)

    _set_switch(client, admin_headers, second_restaurant, False)
    outbox.clear()

    db.expire_all()
    after = db.get(models.Booking, before.id)
    assert (after.id, after.status, after.booking_date, after.booking_time, after.party_size) == snapshot
    listed = client.get(f"/admin/restaurant/{second_restaurant}/bookings", headers=admin_headers)
    assert before.id in [b["id"] for b in listed.json()]
    created = client.post(f"/admin/restaurant/{second_restaurant}/bookings", headers=admin_headers, json={
        "customer_name": "Phoned In", "phone": "0700 3", "email": "phoned@example.com",
        "booking_date": t8._day().isoformat(), "booking_time": "13:00", "party_size": 2})
    assert created.status_code in (200, 201), created.text   # staff can still book for customers
    assert len(outbox.customer()) == 1


def test_public_widget_config_hides_the_book_button_when_off(client, admin_headers, second_restaurant):
    key = _set_switch(client, admin_headers, second_restaurant, False)
    body = client.get(f"/widget/{key}/config").json()
    assert body["booking_enabled"] is False


# --- No settings row: fail closed everywhere, and logged ----------------------------

def test_a_restaurant_without_a_settings_row_cannot_be_booked_on_whatsapp(
    client, monkeypatch, admin_headers, db, second_restaurant, outbox, channel_driver
):
    db.query(models.WidgetConfig).filter_by(restaurant_id=second_restaurant).delete()
    db.commit()
    # Recorded on the module's own logger: another test file runs Alembic
    # in-process, whose logging.config.fileConfig() disables existing loggers
    # for the rest of the test session (the app runs Alembic as a separate
    # process, so production logging is unaffected).
    warnings = []
    monkeypatch.setattr(booking_policy.logger, "warning", lambda message, *args: warnings.append(message % args))
    gemini = Gemini(monkeypatch, _args(customer="No Row Guest"), final_text="Sorry, I can't book here.")
    channel_driver("whatsapp", second_restaurant, None)
    assert llm.BOOKING_TOOL_NAME not in gemini.declared()
    assert _booking(db, second_restaurant, "No Row Guest") is None
    assert warnings == [f"Online booking unavailable: restaurant has no booking settings row "
                        f"(restaurant_id={second_restaurant})"]


def test_a_restaurant_without_a_settings_row_cannot_be_booked_on_chat(
    client, monkeypatch, db, second_restaurant, outbox, channel_driver
):
    db.query(models.WidgetConfig).filter_by(restaurant_id=second_restaurant).delete()
    db.commit()
    gemini = Gemini(monkeypatch, _args(customer="No Row Chat"))
    channel_driver("chat", second_restaurant, None)
    assert llm.BOOKING_TOOL_NAME not in gemini.declared()
    assert _booking(db, second_restaurant, "No Row Chat") is None


# --- Honesty and privacy of the off-state ------------------------------------------

def test_whatsapp_with_booking_off_never_sends_an_empty_reply(
    client, monkeypatch, admin_headers, db, second_restaurant, outbox, channel_driver
):
    """WhatsApp has no other tools, so with booking off the model is offered
    none at all; a stray booking call still gets a plain answer and the
    customer still gets a real reply."""
    key = _set_switch(client, admin_headers, second_restaurant, False)
    gemini = Gemini(monkeypatch, _args(customer="Stray Call"), final_text="Please call us to book.")
    assert channel_driver("whatsapp", second_restaurant, key) == "Please call us to book."
    # No booking tools; since Task 13 WhatsApp has the staff-handoff/support tools.
    assert gemini.declared() == {"request_staff_handoff", "check_support_case"}
    assert gemini.tool_results == [{"status": "rejected", "reason": NOT_AVAILABLE}]


@pytest.mark.parametrize("channel", CHANNELS)
def test_the_off_state_reveals_no_internal_configuration(
    client, monkeypatch, admin_headers, second_restaurant, outbox, channel_driver, channel
):
    key = _set_switch(client, admin_headers, second_restaurant, False)
    gemini = Gemini(monkeypatch)
    channel_driver(channel, second_restaurant, key, "Can I book?")
    rule = gemini.prompt.split(DISABLED_RULE, 1)[1].split("\n5.", 1)[0].lower()
    for internal in ("booking_enabled", "widget", "setting", "config", "admin", "disabled"):
        assert internal not in rule, internal


def test_whatsapp_send_failure_with_booking_off_books_nothing(
    client, monkeypatch, admin_headers, db, second_restaurant, outbox, whatsapp_number
):
    _set_switch(client, admin_headers, second_restaurant, False)
    pnid = whatsapp_number(second_restaurant, phone_number_id=f"10000000078{next(_ids):05d}",
                           display_phone_number=f"+1555078{next(_ids):04d}")
    monkeypatch.setattr(whatsapp_client, "send_text_message",
                        lambda *a, **k: (_ for _ in ()).throw(whatsapp_client.WhatsAppSendError("down")))
    Gemini(monkeypatch, _args(customer="Off And Down"))
    process_incoming_message(pnid, wa._text_message(f"wamid.task10.{next(_ids)}", "447911599999", "Book"))
    assert _booking(db, second_restaurant, "Off And Down") is None and outbox == []
