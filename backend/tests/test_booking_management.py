"""
Receptionist Task 11 — customers change or cancel their own bookings.

Handler-level tests pin the security rules (ownership, no enumeration
hints, guessing limits, server-enforced two-step confirmation, expiry,
concurrency, duplicates). End-to-end tests drive real multi-turn
conversations on the website widget, /chat and WhatsApp with a scripted
fake Gemini. No real email or WhatsApp message is ever sent.
"""

import itertools
import json
import logging
import secrets
from datetime import date, time, timedelta
from types import SimpleNamespace

import pytest

from app import booking_management as bm, config, email_client, llm, models, schemas
from app.booking import create_booking
from app.whatsapp_processing import process_incoming_message

import test_staff_booking_notifications as t8
import test_whatsapp_booking as wa

outbox = t8.outbox                     # re-exported fixture
_staff = t8._staff
_ids = itertools.count(1)
EMAIL, PHONE = "owner.of.booking@example.com", "07700 900555"


def _day(offset=20):
    return date.today() + timedelta(days=offset + next(_ids) % 100)


def _make_booking(db, restaurant_id, *, email=EMAIL, phone=PHONE, party=2, at=time(13, 0), day=None):
    restaurant = db.get(models.Restaurant, restaurant_id)
    return create_booking(db, restaurant, schemas.BookingCreate(
        customer_name="Manage Me", phone=phone, email=email, booking_date=day or _day(),
        booking_time=at, party_size=party))


def _conversation(db, restaurant_id, customer_turns=0):
    conv = models.Conversation(restaurant_id=restaurant_id, public_token=secrets.token_urlsafe(24), channel="web")
    db.add(conv)
    db.flush()
    for _ in range(customer_turns):
        db.add(models.Message(conversation_id=conv.id, role="user", content="hi", triggered_tool_call=False))
    db.commit()
    return conv


def _customer_said(db, conv):
    db.add(models.Message(conversation_id=conv.id, role="user", content="yes", triggered_tool_call=False))
    db.commit()


def _handler(db, restaurant_id, conv, events=None):
    restaurant = db.get(models.Restaurant, restaurant_id)
    return bm.make_manage_tool_handler(db, restaurant, conv, "widget", [], events if events is not None else [])


def _id(booking, ref=None, email=EMAIL, phone=PHONE):
    return {"booking_reference": ref if ref is not None else f"#{booking.id}", "email": email, "phone": phone}


def _reload(db, booking_id):
    db.expire_all()
    return db.get(models.Booking, booking_id)


# --- Ownership ----------------------------------------------------------------------

def test_lookup_needs_reference_email_and_phone_to_all_match(db, second_restaurant):
    booking = _make_booking(db, second_restaurant)
    handle = _handler(db, second_restaurant, _conversation(db, second_restaurant))
    found = handle(bm.LOOKUP_TOOL, _id(booking, email="OWNER.of.booking@example.com", phone="+44 7700 900555"))
    assert found["status"] == "found" and found["booking_reference"] == f"#{booking.id}"
    assert found["party_size"] == 2 and "email" not in found and "phone" not in found


@pytest.mark.parametrize("override", [
    {"email": "someone.else@example.com"},
    {"phone": "07700 900556"},
    {"ref": "#999999999"},
    {"ref": "not a reference"},
    {"email": ""},
    {"phone": "12"},
])
def test_any_mismatch_gets_the_same_generic_answer(db, second_restaurant, override):
    booking = _make_booking(db, second_restaurant)
    handle = _handler(db, second_restaurant, _conversation(db, second_restaurant))
    for tool in bm.MANAGE_TOOL_NAMES:
        assert handle(tool, _id(booking, **override)) == bm.NOT_VERIFIED
    assert _reload(db, booking.id).status == "confirmed"


def test_another_restaurants_booking_is_indistinguishable_from_missing(client, admin_headers, db, second_restaurant):
    other = t8._new_restaurant(client, admin_headers, "Other Manage Bistro")
    theirs = _make_booking(db, other)
    handle = _handler(db, second_restaurant, _conversation(db, second_restaurant))
    for tool in bm.MANAGE_TOOL_NAMES:
        assert handle(tool, _id(theirs)) == bm.NOT_VERIFIED       # correct email+phone, wrong restaurant
    assert _reload(db, theirs.id).status == "confirmed"


def test_guessing_is_locked_per_conversation(db, second_restaurant):
    booking = _make_booking(db, second_restaurant)
    handle = _handler(db, second_restaurant, _conversation(db, second_restaurant))
    for _ in range(bm.MAX_FAILED_PER_CONVERSATION):
        assert handle(bm.LOOKUP_TOOL, _id(booking, email="guess@example.com")) == bm.NOT_VERIFIED
    assert handle(bm.LOOKUP_TOOL, _id(booking)) == bm.LOCKED          # even the right details now


def test_guessing_one_reference_is_locked_across_conversations(db, second_restaurant):
    booking = _make_booking(db, second_restaurant)
    for _ in range(bm.MAX_FAILED_PER_BOOKING):
        handle = _handler(db, second_restaurant, _conversation(db, second_restaurant))
        assert handle(bm.CANCEL_TOOL, _id(booking, phone="07000 000000")) == bm.NOT_VERIFIED
    fresh = _handler(db, second_restaurant, _conversation(db, second_restaurant))
    assert fresh(bm.CANCEL_TOOL, _id(booking)) == bm.LOCKED
    assert _reload(db, booking.id).status == "confirmed"


def test_failure_counters_match_ids_exactly(db, second_restaurant):
    """Failures recorded for conversation/reference 5 must never count for
    50 or 51 (no accidental cross-lockout)."""
    for conversation_id, ref in ((50, 51), (51, 50), (5, 5)):
        db.add(models.AuditEvent(action=bm.VERIFY_FAILED, actor_type="anonymous", restaurant_id=second_restaurant,
                                 details=json.dumps({"booking_ref": ref, "conversation_id": conversation_id},
                                                    sort_keys=True)))
    db.commit()
    since = bm._now() - timedelta(hours=1)
    assert bm._failures(db, second_restaurant, since, conversation_id=5) == 1
    assert bm._failures(db, second_restaurant, since, booking_ref=5) == 1
    assert bm._failures(db, second_restaurant, since, conversation_id=50) == 1


# --- Two-step confirmation ------------------------------------------------------------

def test_cancel_requires_a_later_customer_confirmation(db, second_restaurant):
    booking = _make_booking(db, second_restaurant)
    conv = _conversation(db, second_restaurant, customer_turns=1)
    events = []
    handle = _handler(db, second_restaurant, conv, events)

    proposal = handle(bm.CANCEL_TOOL, _id(booking))
    assert proposal["status"] == "needs_confirmation" and len(proposal["confirmation_code"]) == 8
    assert _reload(db, booking.id).status == "confirmed"                  # nothing changed yet

    same_turn = handle(bm.CANCEL_TOOL, {**_id(booking), "confirmation_code": proposal["confirmation_code"]})
    assert same_turn["status"] == "rejected" and "not confirmed yet" in same_turn["reason"]
    assert _reload(db, booking.id).status == "confirmed"

    _customer_said(db, conv)
    done = handle(bm.CANCEL_TOOL, {**_id(booking), "confirmation_code": proposal["confirmation_code"]})
    assert done["status"] == "cancelled"
    kept = _reload(db, booking.id)
    assert kept is not None and kept.status == "cancelled"               # history kept, never deleted
    assert len(events) == 1


def test_change_revalidates_and_commits_exactly_what_was_confirmed(db, second_restaurant):
    booking = _make_booking(db, second_restaurant, party=2)
    conv = _conversation(db, second_restaurant)
    handle = _handler(db, second_restaurant, conv)
    new_day = booking.booking_date + timedelta(days=1)
    proposal = handle(bm.CHANGE_TOOL, {**_id(booking), "new_date": new_day.isoformat(), "new_time": "19:00",
                                       "new_party_size": 4})
    assert proposal["status"] == "needs_confirmation"
    assert f"to {new_day} 19:00 for 4" in proposal["proposed_change"]
    _customer_said(db, conv)
    # The model cannot smuggle different values into the commit: the proposal's are used.
    done = handle(bm.CHANGE_TOOL, {**_id(booking), "new_time": "21:00", "new_party_size": 9,
                                   "confirmation_code": proposal["confirmation_code"]})
    assert done["status"] == "changed"
    after = _reload(db, booking.id)
    assert (after.booking_date, after.booking_time, after.party_size) == (new_day, time(19, 0), 4)


@pytest.mark.parametrize("change, reason", [
    ({"new_time": "03:00"}, "outside opening hours"),
    ({"new_party_size": 500}, "aren't valid"),
    ({"new_date": "2000-01-01"}, "aren't valid"),
    ({}, "Say what should change"),
])
def test_invalid_or_unavailable_changes_are_refused_before_any_proposal(db, second_restaurant, change, reason):
    booking = _make_booking(db, second_restaurant)
    handle = _handler(db, second_restaurant, _conversation(db, second_restaurant))
    result = handle(bm.CHANGE_TOOL, {**_id(booking), **change})
    assert result["status"] == "rejected" and reason in result["reason"]
    assert db.query(models.AuditEvent).filter_by(action=bm.PROPOSED, restaurant_id=second_restaurant).filter(
        models.AuditEvent.details.like(f'%"booking_id": {booking.id},%')).count() == 0


def test_slot_taken_between_proposal_and_confirmation_is_refused(db, second_restaurant):
    restaurant = db.get(models.Restaurant, second_restaurant)
    booking = _make_booking(db, second_restaurant, party=2)
    conv = _conversation(db, second_restaurant)
    handle = _handler(db, second_restaurant, conv)
    new_day = booking.booking_date + timedelta(days=2)
    proposal = handle(bm.CHANGE_TOOL, {**_id(booking), "new_date": new_day.isoformat(), "new_party_size": 2})
    remaining = restaurant.seating_capacity                                # someone else fills it
    for i in range(3):
        size = min(20, remaining)
        if size:
            _make_booking(db, second_restaurant, email=f"fill{i}@example.com", phone=f"0700 10{i}",
                          day=new_day, party=size)
            remaining -= size
    _customer_said(db, conv)
    result = handle(bm.CHANGE_TOOL, {**_id(booking), "confirmation_code": proposal["confirmation_code"]})
    assert result["status"] == "rejected" and "don't have space" in result["reason"]
    assert _reload(db, booking.id).booking_date == booking.booking_date


def test_concurrent_changes_only_the_first_confirmed_one_applies(db, second_restaurant):
    booking = _make_booking(db, second_restaurant)
    conv_a, conv_b = _conversation(db, second_restaurant), _conversation(db, second_restaurant)
    a, b = _handler(db, second_restaurant, conv_a), _handler(db, second_restaurant, conv_b)
    pa = a(bm.CHANGE_TOOL, {**_id(booking), "new_time": "18:00"})
    pb = b(bm.CANCEL_TOOL, _id(booking))
    _customer_said(db, conv_a)
    _customer_said(db, conv_b)
    assert a(bm.CHANGE_TOOL, {**_id(booking), "confirmation_code": pa["confirmation_code"]})["status"] == "changed"
    second = b(bm.CANCEL_TOOL, {**_id(booking), "confirmation_code": pb["confirmation_code"]})
    assert second["status"] == "rejected" and "changed since" in second["reason"]
    after = _reload(db, booking.id)
    assert after.status == "confirmed" and after.booking_time == time(18, 0)


def test_repeating_a_confirmed_request_is_a_no_op(db, second_restaurant):
    booking = _make_booking(db, second_restaurant)
    conv = _conversation(db, second_restaurant)
    events = []
    handle = _handler(db, second_restaurant, conv, events)
    code = handle(bm.CANCEL_TOOL, _id(booking))["confirmation_code"]
    _customer_said(db, conv)
    assert handle(bm.CANCEL_TOOL, {**_id(booking), "confirmation_code": code})["status"] == "cancelled"
    again = handle(bm.CANCEL_TOOL, {**_id(booking), "confirmation_code": code})
    assert again["status"] == "already_done"
    assert len(events) == 2 and events[0] == events[1]                     # same change, de-duplicated later
    assert db.query(models.AuditEvent).filter_by(action=bm.CANCELLED, restaurant_id=second_restaurant).filter(
        models.AuditEvent.details.like(f'%"booking_id": {booking.id},%')).count() == 1


@pytest.mark.parametrize("tamper", ["other_conversation", "other_action", "expired", "made_up"])
def test_confirmation_codes_cannot_be_reused_elsewhere(db, second_restaurant, monkeypatch, tamper):
    booking = _make_booking(db, second_restaurant)
    conv = _conversation(db, second_restaurant)
    handle = _handler(db, second_restaurant, conv)
    code = handle(bm.CANCEL_TOOL, _id(booking))["confirmation_code"]
    _customer_said(db, conv)
    tool, use = bm.CANCEL_TOOL, handle
    if tamper == "other_conversation":
        other = _conversation(db, second_restaurant, customer_turns=3)
        use = _handler(db, second_restaurant, other)
    elif tamper == "other_action":
        tool = bm.CHANGE_TOOL
    elif tamper == "expired":
        monkeypatch.setattr(bm, "PROPOSAL_TTL", timedelta(seconds=-1))
    else:
        code = "DEADBEEF"
    result = use(tool, {**_id(booking), "confirmation_code": code})
    assert result["status"] == "rejected"
    assert _reload(db, booking.id).status == "confirmed"


def test_cancelled_bookings_cannot_be_changed(db, second_restaurant):
    booking = _make_booking(db, second_restaurant)
    booking.status = "cancelled"
    db.commit()
    handle = _handler(db, second_restaurant, _conversation(db, second_restaurant))
    assert handle(bm.CHANGE_TOOL, {**_id(booking), "new_time": "18:00"})["status"] == "rejected"
    assert handle(bm.CANCEL_TOOL, _id(booking))["status"] == "already_cancelled"


def test_audit_history_holds_no_contact_details(db, second_restaurant):
    booking = _make_booking(db, second_restaurant)
    conv = _conversation(db, second_restaurant)
    handle = _handler(db, second_restaurant, conv)
    handle(bm.LOOKUP_TOOL, _id(booking, email="wrong@example.com"))
    code = handle(bm.CHANGE_TOOL, {**_id(booking), "new_time": "18:30"})["confirmation_code"]
    _customer_said(db, conv)
    handle(bm.CHANGE_TOOL, {**_id(booking), "confirmation_code": code})
    rows = db.query(models.AuditEvent).filter(models.AuditEvent.action.like("booking.%"),
                                              models.AuditEvent.restaurant_id == second_restaurant).all()
    text = json.dumps([r.details for r in rows])
    for secret in (EMAIL, "wrong@example.com", "900555", "Manage Me"):
        assert secret not in text


# --- Notifications ---------------------------------------------------------------------

def _commit_cancel(db, restaurant_id, booking):
    conv = _conversation(db, restaurant_id)
    events = []
    handle = _handler(db, restaurant_id, conv, events)
    code = handle(bm.CANCEL_TOOL, _id(booking))["confirmation_code"]
    _customer_said(db, conv)
    handle(bm.CANCEL_TOOL, {**_id(booking), "confirmation_code": code})
    return events[0]


def test_staff_and_customer_are_each_told_once(db, second_restaurant, outbox):
    owner = _staff(second_restaurant, "owner")
    booking = _make_booking(db, second_restaurant)
    event_id = _commit_cancel(db, second_restaurant, booking)
    bm.send_booking_change_notifications(event_id)
    bm.send_booking_change_notifications(event_id)                         # duplicate run
    sent = [e for e in outbox if e["log_label"].startswith(("staff_booking_change", "customer_booking_change"))]
    assert sorted(e["to"] for e in sent) == sorted([owner, EMAIL])
    staff = next(e for e in sent if e["to"] == owner)
    customer = next(e for e in sent if e["to"] == EMAIL)
    assert f"Booking #{booking.id} cancelled by the customer" in staff["subject"]
    assert "has been cancelled" in customer["text"] and "If you didn't ask for this" in customer["text"]


def test_email_failure_never_undoes_the_change(db, second_restaurant, outbox, monkeypatch):
    _staff(second_restaurant, "owner")
    monkeypatch.setattr(t8.sbn, "_sleep", lambda s: None)

    def down(**kwargs):
        raise email_client.EmailPermanentError("rejected", "http_422")

    monkeypatch.setattr(email_client, "send_email", down)
    booking = _make_booking(db, second_restaurant)
    event_id = _commit_cancel(db, second_restaurant, booking)
    bm.send_booking_change_notifications(event_id)                          # must not raise
    assert _reload(db, booking.id).status == "cancelled"
    assert db.query(models.AuditEvent).filter(models.AuditEvent.action.in_(
        (bm.STAFF_NOTIFIED, bm.CUSTOMER_NOTIFIED))).filter(
        models.AuditEvent.details == json.dumps({"change_event_id": event_id})).count() == 0   # not claimed


def test_another_restaurants_staff_are_never_told(client, admin_headers, db, second_restaurant, outbox):
    mine = _staff(second_restaurant, "owner")
    other = t8._new_restaurant(client, admin_headers, "Notify Neighbour")
    theirs = _staff(other, "owner")
    booking = _make_booking(db, other)
    bm.send_booking_change_notifications(_commit_cancel(db, other, booking))
    recipients = {e["to"] for e in outbox}
    assert theirs in recipients and mine not in recipients


# --- End to end on every channel ---------------------------------------------------------

class ScriptedGemini:
    """Each customer message: optionally one tool call, then a reply."""

    def __init__(self, monkeypatch):
        self.turns, self.results, self.configs = [], [], []
        monkeypatch.setattr(llm.client.models, "generate_content", self)

    def plan(self, tool=None, args=None, reply="OK"):
        self.turns.append({"tool": tool, "args": args, "reply": reply, "called": False})

    def __call__(self, model, contents, config):
        self.configs.append(config)
        turn = self.turns[0]
        part = contents[-1].parts[0]
        if getattr(part, "function_response", None) is not None:
            self.results.append(dict(part.function_response.response))
            self.turns.pop(0)
            return SimpleNamespace(text=turn["reply"], function_calls=[],
                                   candidates=[SimpleNamespace(content=SimpleNamespace(role="model", parts=[]))])
        if turn["tool"] and not turn["called"]:
            turn["called"] = True
            args = turn["args"]() if callable(turn["args"]) else turn["args"]
            return SimpleNamespace(text=None, function_calls=[SimpleNamespace(name=turn["tool"], args=args)],
                                   candidates=[SimpleNamespace(content=SimpleNamespace(role="model", parts=[]))])
        self.turns.pop(0)
        return SimpleNamespace(text=turn["reply"], function_calls=[],
                               candidates=[SimpleNamespace(content=SimpleNamespace(role="model", parts=[]))])

    def declared(self, i=-1):
        return {d.name for t in (self.configs[i].tools or []) for d in t.function_declarations}


@pytest.fixture()
def conversation_on(client, monkeypatch, admin_headers, whatsapp_number):
    """conversation_on(channel, restaurant_id, booking_on=True) -> send(text) keeping one conversation."""
    replies = wa._stub_send_ok(monkeypatch)

    def start(channel, restaurant_id, booking_on=True):
        r = client.post(f"/admin/restaurant/{restaurant_id}/widget-config",
                        json={"is_active": True, "booking_enabled": booking_on}, headers=admin_headers)
        key, state = r.json()["widget_key"], {"token": None}
        if channel == "whatsapp":
            n = next(_ids)
            state["pnid"] = whatsapp_number(restaurant_id, phone_number_id=f"10000000066{n:05d}",
                                            display_phone_number=f"+1555066{n:04d}")
            state["sender"] = f"4479116{n:05d}"

        def send(text):
            if channel == "widget":
                headers = {"X-Conversation-Token": state["token"]} if state["token"] else {}
                resp = client.post(f"/widget/{key}/chat", json={"message": text}, headers=headers)
                state["token"] = resp.headers["X-Conversation-Token"]
                return resp.json()["reply"]
            if channel == "chat":
                monkeypatch.setattr(config, "DEMO_CHAT_RESTAURANT_ID", restaurant_id)
                body = {"message": text, **({"conversation_token": state["token"]} if state["token"] else {})}
                resp = client.post("/chat", json=body)
                state["token"] = resp.headers["X-Conversation-Token"]
                return resp.json()["reply"]
            process_incoming_message(state["pnid"], wa._text_message(f"wamid.t11.{next(_ids)}", state["sender"], text))
            return replies[-1][2]

        return send

    return start


@pytest.mark.parametrize("channel", ["widget", "chat", "whatsapp"])
def test_customer_changes_a_booking_end_to_end(
    db, second_restaurant, monkeypatch, outbox, conversation_on, channel
):
    owner = _staff(second_restaurant, "owner")
    booking = _make_booking(db, second_restaurant)
    gemini = ScriptedGemini(monkeypatch)
    send = conversation_on(channel, second_restaurant)

    gemini.plan(bm.CHANGE_TOOL, {**_id(booking), "new_time": "19:30"}, "Change to 19:30 — reply yes to confirm.")
    assert send("Move my booking to 7:30pm") == "Change to 19:30 — reply yes to confirm."
    code = gemini.results[-1]["confirmation_code"]
    assert {bm.LOOKUP_TOOL, bm.CHANGE_TOOL, bm.CANCEL_TOOL} <= gemini.declared()
    assert _reload(db, booking.id).booking_time == time(13, 0)

    gemini.plan(bm.CHANGE_TOOL, {**_id(booking), "confirmation_code": code}, "Done — it's now 19:30.")
    assert send("yes") == "Done — it's now 19:30."
    assert gemini.results[-1]["status"] == "changed"
    assert _reload(db, booking.id).booking_time == time(19, 30)
    assert {e["to"] for e in outbox} == {owner, EMAIL}                       # staff + the booking's owner


@pytest.mark.parametrize("channel", ["widget", "chat", "whatsapp"])
def test_customer_cancels_a_booking_end_to_end(db, second_restaurant, monkeypatch, outbox, conversation_on, channel):
    _staff(second_restaurant, "owner")
    booking = _make_booking(db, second_restaurant)
    gemini = ScriptedGemini(monkeypatch)
    send = conversation_on(channel, second_restaurant)
    gemini.plan(bm.CANCEL_TOOL, _id(booking), "Cancel it? Reply yes.")
    send("Please cancel my booking")
    code = gemini.results[-1]["confirmation_code"]
    gemini.plan(bm.CANCEL_TOOL, {**_id(booking), "confirmation_code": code}, "Cancelled.")
    send("yes")
    assert _reload(db, booking.id).status == "cancelled"
    assert any("has been cancelled" in e["text"] for e in outbox if e["to"] == EMAIL)


@pytest.mark.parametrize("channel", ["widget", "chat", "whatsapp"])
def test_booking_switch_off_offers_no_management(db, second_restaurant, monkeypatch, outbox, conversation_on, channel):
    booking = _make_booking(db, second_restaurant)
    gemini = ScriptedGemini(monkeypatch)
    send = conversation_on(channel, second_restaurant, booking_on=False)
    gemini.plan(bm.CANCEL_TOOL, _id(booking), "Please call us to cancel.")
    send("Cancel my booking")
    assert not ({bm.LOOKUP_TOOL, bm.CHANGE_TOOL, bm.CANCEL_TOOL} & gemini.declared(0))
    assert "Existing bookings:" not in gemini.configs[0].system_instruction
    assert gemini.results[-1]["status"] == "rejected"
    assert _reload(db, booking.id).status == "confirmed" and outbox == []


def test_new_bookings_and_their_notifications_still_work_with_management_offered(
    db, second_restaurant, monkeypatch, outbox, conversation_on
):
    owner = _staff(second_restaurant, "owner")
    gemini = ScriptedGemini(monkeypatch)
    send = conversation_on("widget", second_restaurant)
    gemini.plan(llm.BOOKING_TOOL_NAME, t8._args(customer="Fresh Booking"), "Booked!")
    assert send("Table for 4") == "Booked!"
    assert gemini.results[-1]["status"] == "confirmed"
    assert {llm.BOOKING_TOOL_NAME, bm.CHANGE_TOOL} <= gemini.declared()
    assert [e["to"] for e in outbox.staff()] == [owner] and len(outbox.customer()) == 1


def test_management_logs_no_customer_details(db, second_restaurant, outbox, caplog):
    booking = _make_booking(db, second_restaurant)
    with caplog.at_level(logging.DEBUG):
        _commit_cancel(db, second_restaurant, booking)
        handle = _handler(db, second_restaurant, _conversation(db, second_restaurant))
        handle(bm.LOOKUP_TOOL, _id(booking, email="nope@example.com"))
    for secret in (EMAIL, "nope@example.com", "900555", "Manage Me"):
        assert secret not in caplog.text
