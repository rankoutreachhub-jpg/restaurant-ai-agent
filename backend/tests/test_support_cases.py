"""
Receptionist Task 13 — customer support cases.

Cases are created by the AI handoff on the website widget, /chat and (new)
WhatsApp; staff work them through the authenticated Support API. Gemini,
the WhatsApp Send API and the final email send are fakes: no real message
or email is ever sent.
"""

import itertools
import json
import secrets
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError

from app import config, email_client, llm, models, orders, staff_handoff, support, whatsapp_client
from app.database import SessionLocal
from app.main import app
from app.whatsapp_processing import process_incoming_message
from phase1_support import create_password_user, login, unique_email

import test_staff_booking_notifications as t8
import test_whatsapp_booking as wa

outbox = t8.outbox                       # re-exported fixture (email configured, sends recorded)
PASSWORD = "support cases passphrase"
_ids = itertools.count(1)
HANDOFF = staff_handoff.HANDOFF_TOOL_NAME
CHECK = support.CHECK_TOOL


# --- Helpers ---------------------------------------------------------------------------

def _now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Gemini:
    """Optionally one tool call, then a text reply. Records configs and tool results."""

    def __init__(self, monkeypatch, tool=None, args=None, reply="Thanks!", fail_second=False):
        self.configs, self.results = [], []
        self.tool, self.args, self.reply, self.fail_second = tool, args, reply, fail_second
        monkeypatch.setattr(llm.client.models, "generate_content", self)

    def __call__(self, model, contents, config):
        self.configs.append(config)
        if len(self.configs) == 1 and self.tool:
            return SimpleNamespace(text=None, function_calls=[SimpleNamespace(name=self.tool, args=self.args)],
                                   candidates=[SimpleNamespace(content=SimpleNamespace(role="model", parts=[]))])
        if self.fail_second:
            raise RuntimeError("simulated Gemini failure")
        part = contents[-1].parts[0]
        if getattr(part, "function_response", None) is not None:
            self.results.append(dict(part.function_response.response))
        return SimpleNamespace(text=self.reply, function_calls=[],
                               candidates=[SimpleNamespace(content=SimpleNamespace(role="model", parts=[]))])

    def declared(self):
        return {d.name for t in (self.configs[0].tools or []) for d in t.function_declarations}


def _handoff_args(reason="complaint", summary="Cold food, wants a manager.", **extra):
    return {"reason": reason, "summary": summary, **extra}


def _widget(client, admin_headers, restaurant_id):
    r = client.post(f"/admin/restaurant/{restaurant_id}/widget-config", json={"is_active": True},
                    headers=admin_headers)
    assert r.status_code == 201, r.text
    return r.json()["widget_key"]


def _widget_chat(client, key, text, token=None):
    headers = {"X-Conversation-Token": token} if token else {}
    r = client.post(f"/widget/{key}/chat", json={"message": text}, headers=headers)
    return r, r.headers.get("X-Conversation-Token")


def _cases(db, restaurant_id):
    db.expire_all()
    return db.query(models.SupportCase).filter_by(restaurant_id=restaurant_id).order_by(models.SupportCase.id).all()


def _seed_case(db, restaurant_id, *, channel="widget", status="new", email=None, phone="07700 900123",
               external_id=None, user_message_at=None, subject="Needs help", category="complaint"):
    conv = models.Conversation(restaurant_id=restaurant_id, public_token=secrets.token_urlsafe(24),
                               channel=channel, external_id=external_id)
    db.add(conv)
    db.flush()
    db.add(models.Message(conversation_id=conv.id, role="user", content="I need help",
                          triggered_tool_call=False, created_at=user_message_at or _now()))
    case = models.SupportCase(restaurant_id=restaurant_id, conversation_id=conv.id, channel=channel,
                              subject=subject, category=category, priority="normal", status=status,
                              customer_name="Casey Customer", customer_phone=phone, customer_email=email,
                              initial_message="I need help")
    db.add(case)
    db.commit()
    return case


def _post(c, headers, restaurant_id, case_id, action, payload):
    return c.post(f"/admin/restaurant/{restaurant_id}/support/cases/{case_id}/{action}", headers=headers,
                  json=payload)


@pytest.fixture()
def staff():
    """staff(restaurant_id, role=None, platform_role=None) -> (signed-in https client, admin_user_id)."""
    opened = []

    def make(restaurant_id, role=None, platform_role=None):
        email = unique_email(role or platform_role)
        db = SessionLocal()
        user_id = create_password_user(db, email, PASSWORD, platform_role=platform_role,
                                       restaurant_roles=[(restaurant_id, role)] if role else [])
        db.close()
        c = TestClient(app, base_url="https://testserver")
        c.__enter__()
        r = login(c, email, PASSWORD)
        assert r.status_code == 200, r.text
        c.headers["X-CSRF-Token"] = r.json()["csrf_token"]
        opened.append(c)
        return c, user_id

    yield make
    for c in opened:
        c.__exit__(None, None, None)


@pytest.fixture()
def no_wait(monkeypatch):
    monkeypatch.setattr(t8.sbn, "_sleep", lambda s: None)


# --- Creation through every channel -------------------------------------------------------

def test_widget_handoff_creates_a_complete_support_case(client, monkeypatch, admin_headers, db,
                                                        second_restaurant, outbox):
    owner = t8._staff(second_restaurant, "owner")
    key = _widget(client, admin_headers, second_restaurant)
    gemini = Gemini(monkeypatch, HANDOFF, _handoff_args(customer_name="Ada", email="ada@example.com",
                                                         phone="07700 900111"), reply="Passed to the team.")
    r, token = _widget_chat(client, key, "My soup was cold and I want to speak to a manager")
    assert r.status_code == 200 and {HANDOFF, CHECK} <= gemini.declared()

    [case] = _cases(db, second_restaurant)
    assert gemini.results[0]["support_reference"] == f"SC-{case.id}"
    assert (case.channel, case.category, case.priority, case.status) == ("widget", "complaint", "high", "new")
    assert case.subject == "Cold food, wants a manager."
    assert case.initial_message == "My soup was cold and I want to speak to a manager"
    assert (case.customer_name, case.customer_email, case.customer_phone) == ("Ada", "ada@example.com",
                                                                              "07700 900111")
    conv = db.query(models.Conversation).filter_by(public_token=token).one()
    assert case.conversation_id == conv.id and conv.needs_attention is True
    assert [(m.kind, m.body) for m in case.messages] == [("customer", case.initial_message)]
    assert [(e.event_type, e.to_value, e.actor_type) for e in case.events] == [("status", "new", "customer")]
    [staff_mail] = [e for e in outbox if e["to"] == owner]
    assert f"Support case: SC-{case.id}" in staff_mail["text"] and "soup" not in staff_mail["text"]


def test_demo_chat_creates_a_case_and_allergy_is_urgent(client, monkeypatch, db, second_restaurant, outbox):
    monkeypatch.setattr(config, "DEMO_CHAT_RESTAURANT_ID", second_restaurant)
    Gemini(monkeypatch, HANDOFF, _handoff_args(reason="allergy_or_safety", summary="Nut allergy question."))
    assert client.post("/chat", json={"message": "Is the curry safe for a nut allergy?"}).status_code == 200
    [case] = _cases(db, second_restaurant)
    assert (case.channel, case.priority) == ("web", "urgent")


def test_whatsapp_now_hands_off_and_creates_a_case(client, monkeypatch, db, second_restaurant, outbox,
                                                   whatsapp_number):
    owner = t8._staff(second_restaurant, "owner")
    replies = wa._stub_send_ok(monkeypatch)
    n = next(_ids)
    pnid = whatsapp_number(second_restaurant, phone_number_id=f"10000000044{n:05d}",
                           display_phone_number=f"+1555044{n:04d}")
    sender = f"4479119{n:05d}"
    gemini = Gemini(monkeypatch, HANDOFF, _handoff_args(), reply="I've passed this to the team.")
    process_incoming_message(pnid, wa._text_message(f"wamid.t13.{n}", sender, "I want a manager"))

    assert {HANDOFF, CHECK} <= gemini.declared()
    prompt = gemini.configs[0].system_instruction
    assert "call request_staff_handoff once" in prompt and "you'll flag it to the team" not in prompt
    [case] = _cases(db, second_restaurant)
    assert case.channel == "whatsapp" and case.customer_phone == "+" + sender
    assert len(replies) == 1 and [e["to"] for e in outbox] == [owner]


def test_failed_reply_creates_no_case(client, monkeypatch, admin_headers, db, second_restaurant, outbox):
    key = _widget(client, admin_headers, second_restaurant)
    Gemini(monkeypatch, HANDOFF, _handoff_args(), fail_second=True)
    r, _ = _widget_chat(client, key, "help")
    assert r.status_code == 500 and _cases(db, second_restaurant) == []


# --- Duplicates and follow-ups ------------------------------------------------------------

def test_repeated_handoffs_and_messages_in_one_conversation_use_one_case(client, monkeypatch, admin_headers, db,
                                                                         second_restaurant, outbox):
    key = _widget(client, admin_headers, second_restaurant)
    Gemini(monkeypatch, HANDOFF, _handoff_args())
    _, token = _widget_chat(client, key, "first message")
    gemini = Gemini(monkeypatch, HANDOFF, _handoff_args(summary="Still waiting", email="late@example.com"))
    _widget_chat(client, key, "second message", token)
    assert gemini.results[0]["status"] == "already_flagged"
    Gemini(monkeypatch, None, reply="Noted.")
    _widget_chat(client, key, "third message", token)

    [case] = _cases(db, second_restaurant)
    assert gemini.results[0]["support_reference"] == f"SC-{case.id}"
    assert [m.body for m in case.messages if m.kind == "customer"] == ["first message", "second message",
                                                                       "third message"]
    assert case.customer_email == "late@example.com"                 # filled in when given later


def test_a_customer_message_reopens_a_case_waiting_for_them(client, monkeypatch, admin_headers, db,
                                                            second_restaurant, outbox):
    key = _widget(client, admin_headers, second_restaurant)
    Gemini(monkeypatch, HANDOFF, _handoff_args())
    _, token = _widget_chat(client, key, "help")
    [case] = _cases(db, second_restaurant)
    assert _post(client, admin_headers, second_restaurant, case.id, "status",
                 {"to_status": "waiting_for_customer", "expected_version": case.version}).status_code == 200
    Gemini(monkeypatch, None, reply="Thanks, passing that on.")
    _widget_chat(client, key, "Here is my booking number", token)
    [case] = _cases(db, second_restaurant)
    assert case.status == "open"
    assert ("waiting_for_customer", "open", "customer") in [(e.from_value, e.to_value, e.actor_type)
                                                            for e in case.events]


def test_a_new_problem_after_resolution_opens_a_new_case(client, monkeypatch, admin_headers, db,
                                                         second_restaurant, outbox):
    key = _widget(client, admin_headers, second_restaurant)
    Gemini(monkeypatch, HANDOFF, _handoff_args())
    _, token = _widget_chat(client, key, "problem one")
    [first] = _cases(db, second_restaurant)
    _post(client, admin_headers, second_restaurant, first.id, "status",
          {"to_status": "resolved", "expected_version": first.version})
    Gemini(monkeypatch, HANDOFF, _handoff_args(summary="Bill is wrong"))
    _widget_chat(client, key, "problem two", token)
    cases = _cases(db, second_restaurant)
    assert [c.status for c in cases] == ["resolved", "new"] and cases[1].subject == "Bill is wrong"


def test_database_allows_only_one_open_case_per_conversation(db, second_restaurant):
    case = _seed_case(db, second_restaurant)
    db.add(models.SupportCase(restaurant_id=second_restaurant, conversation_id=case.conversation_id,
                              channel="widget", subject="dup", category="other", priority="normal", status="open"))
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()
    db.add(models.SupportCase(restaurant_id=second_restaurant, conversation_id=case.conversation_id,
                              channel="widget", subject="old", category="other", priority="normal",
                              status="closed"))
    db.commit()                                                       # closed cases don't count


# --- AI lookup ------------------------------------------------------------------------------

def test_customers_see_status_and_replies_but_never_internal_notes(client, monkeypatch, admin_headers, db,
                                                                   second_restaurant, outbox, no_wait):
    key = _widget(client, admin_headers, second_restaurant)
    Gemini(monkeypatch, HANDOFF, _handoff_args(email="c@example.com"))
    _, token = _widget_chat(client, key, "help")
    [case] = _cases(db, second_restaurant)
    _post(client, admin_headers, second_restaurant, case.id, "messages",
          {"kind": "internal_note", "body": "SECRET: customer was rude last time"})
    _post(client, admin_headers, second_restaurant, case.id, "messages",
          {"kind": "staff_reply", "body": "Sorry! We'll refund the soup."})

    gemini = Gemini(monkeypatch, CHECK, {}, reply="Here's an update.")
    _widget_chat(client, key, "any news?", token)
    result = gemini.results[0]
    assert result["status"] == "found" and result["support_reference"] == f"SC-{case.id}"
    assert [r["text"] for r in result["staff_replies"]] == ["Sorry! We'll refund the soup."]
    assert "SECRET" not in json.dumps(result)


def test_lookup_by_reference_needs_matching_contact_and_restaurant(client, admin_headers, db, second_restaurant):
    case = _seed_case(db, second_restaurant, email="who@example.com", phone="07700 900456")
    restaurant = db.get(models.Restaurant, second_restaurant)
    stranger = models.Conversation(restaurant_id=second_restaurant, public_token=secrets.token_urlsafe(24),
                                   channel="widget")
    db.add(stranger)
    db.commit()
    look = support.make_support_lookup_handler(db, restaurant, stranger)
    ref = f"SC-{case.id}"
    assert look({"support_reference": ref, "contact": "WHO@example.com"})["status"] == "found"
    assert look({"support_reference": ref, "contact": "+44 7700 900456"})["status"] == "found"
    assert look({"support_reference": ref, "contact": "someone@else.com"})["status"] == "not_found"
    other = t8._new_restaurant(client, admin_headers, "Lookup Neighbour")
    other_conv = models.Conversation(restaurant_id=other, public_token=secrets.token_urlsafe(24), channel="widget")
    db.add(other_conv)
    db.commit()
    elsewhere = support.make_support_lookup_handler(db, db.get(models.Restaurant, other), other_conv)
    assert elsewhere({"support_reference": ref, "contact": "who@example.com"})["status"] == "not_found"


def test_lookup_guessing_is_locked(db, second_restaurant):
    case = _seed_case(db, second_restaurant, email="real@example.com")
    conv = models.Conversation(restaurant_id=second_restaurant, public_token=secrets.token_urlsafe(24),
                               channel="widget")
    db.add(conv)
    db.commit()
    look = support.make_support_lookup_handler(db, db.get(models.Restaurant, second_restaurant), conv)
    for _ in range(support.MAX_FAILED_LOOKUPS_PER_CONVERSATION):
        assert look({"support_reference": f"SC-{case.id}", "contact": "guess@example.com"})["status"] == "not_found"
    assert look({"support_reference": f"SC-{case.id}", "contact": "real@example.com"})["status"] == "locked"


# --- Staff inbox: listing, search, detail ------------------------------------------------------

def test_list_search_filters_and_detail(client, admin_headers, db, second_restaurant):
    urgent = _seed_case(db, second_restaurant, subject="Allergic reaction", category="allergy_or_safety")
    urgent.priority = "urgent"
    normal = _seed_case(db, second_restaurant, subject="Lost umbrella", category="other", email="find@me.com")
    done = _seed_case(db, second_restaurant, subject="Old issue", status="resolved")
    db.commit()
    base = f"/admin/restaurant/{second_restaurant}/support/cases"
    active = client.get(base, headers=admin_headers).json()
    assert [c["id"] for c in active] == [urgent.id, normal.id]          # urgent first
    assert [c["id"] for c in client.get(f"{base}?group=done", headers=admin_headers).json()] == [done.id]
    for q, expected in ((f"SC-{normal.id}", [normal.id]), ("umbrella", [normal.id]), ("find@me", [normal.id]),
                        ("ALLERGIC", [urgent.id])):
        assert [c["id"] for c in client.get(f"{base}?q={q}", headers=admin_headers).json()] == expected, q
    assert [c["id"] for c in client.get(f"{base}?priority=urgent", headers=admin_headers).json()] == [urgent.id]
    assert [c["id"] for c in client.get(f"{base}?category=other", headers=admin_headers).json()] == [normal.id]
    assert client.get(f"{base}?status=bogus", headers=admin_headers).status_code == 422
    detail = client.get(f"{base}/{normal.id}", headers=admin_headers).json()
    assert detail["reference"] == f"SC-{normal.id}" and detail["transcript"][0]["content"] == "I need help"
    assert detail["allowed_next"] == list(support.TRANSITIONS["new"])


# --- Transitions, assignment, priority, conflicts ---------------------------------------------------

def test_full_lifecycle_with_history_and_reopen(client, admin_headers, db, second_restaurant, outbox, no_wait):
    case = _seed_case(db, second_restaurant)
    version = case.version
    for to in ("open", "in_progress", "waiting_for_customer", "in_progress", "resolved", "open", "resolved",
               "closed"):
        r = _post(client, admin_headers, second_restaurant, case.id, "status",
                  {"to_status": to, "expected_version": version})
        assert r.status_code == 200, (to, r.text)
        version = r.json()["version"]
        assert r.json()["status"] == to
    body = r.json()
    assert body["closed_at"] and body["allowed_next"] == []
    assert [e["to_value"] for e in body["events"] if e["event_type"] == "status"][-3:] == ["open", "resolved",
                                                                                           "closed"]
    audit = db.query(models.AuditEvent).filter_by(action="support.status_changed",
                                                  restaurant_id=second_restaurant).count()
    assert audit == 8


@pytest.mark.parametrize("start, to", [("closed", "open"), ("closed", "resolved"), ("resolved", "in_progress"),
                                       ("new", "new"), ("resolved", "waiting_for_customer")])
def test_invalid_transitions_are_refused(client, admin_headers, db, second_restaurant, start, to):
    case = _seed_case(db, second_restaurant, status=start)
    r = _post(client, admin_headers, second_restaurant, case.id, "status",
              {"to_status": to, "expected_version": case.version})
    assert r.status_code == 409 and r.json()["case"]["status"] == start


def test_unknown_status_and_priority_are_rejected(client, admin_headers, db, second_restaurant):
    case = _seed_case(db, second_restaurant)
    assert _post(client, admin_headers, second_restaurant, case.id, "status",
                 {"to_status": "deleted", "expected_version": 1}).status_code == 422
    assert _post(client, admin_headers, second_restaurant, case.id, "priority",
                 {"priority": "critical", "expected_version": 1}).status_code == 422


@pytest.mark.parametrize("action, payload", [
    ("status", {"to_status": "open"}), ("priority", {"priority": "high"}), ("assign", {"admin_user_id": None}),
])
def test_stale_changes_get_a_conflict_with_the_current_case(client, admin_headers, db, second_restaurant,
                                                            action, payload):
    case = _seed_case(db, second_restaurant)
    first = _post(client, admin_headers, second_restaurant, case.id, "status",
                  {"to_status": "in_progress", "expected_version": case.version})
    assert first.status_code == 200
    stale = _post(client, admin_headers, second_restaurant, case.id, action, {**payload, "expected_version": 1})
    assert stale.status_code == 409 and "changed by someone else" in stale.json()["detail"]
    assert stale.json()["case"]["status"] == "in_progress" and stale.json()["case"]["version"] == 2


def test_concurrent_status_updates_only_one_wins(db, second_restaurant):
    case = _seed_case(db, second_restaurant)
    actor = SimpleNamespace(auth_method="session", admin_user_id=None)
    support.change_status(db, case, "open", 1, actor)
    stale = db.get(models.SupportCase, case.id)
    stale.status = "new"                                              # an out-of-date in-memory view
    with pytest.raises(support.CaseConflict):
        support._apply(db, stale, 1, {"status": "closed"})
    db.expire_all()
    assert db.get(models.SupportCase, case.id).status == "open"


def test_assignment_and_priority(client, admin_headers, staff, db, second_restaurant):
    case = _seed_case(db, second_restaurant)
    _, manager_id = staff(second_restaurant, "manager")
    _, kitchen_id = staff(second_restaurant, "kitchen_staff")
    other = t8._new_restaurant(client, admin_headers, "Assign Neighbour")
    _, outsider_id = staff(other, "owner")
    listed = client.get(f"/admin/restaurant/{second_restaurant}/support/staff", headers=admin_headers).json()
    assert manager_id in [s["id"] for s in listed] and kitchen_id not in [s["id"] for s in listed]
    for bad in (kitchen_id, outsider_id):
        assert _post(client, admin_headers, second_restaurant, case.id, "assign",
                     {"admin_user_id": bad, "expected_version": 1}).status_code == 422
    r = _post(client, admin_headers, second_restaurant, case.id, "assign",
              {"admin_user_id": manager_id, "expected_version": 1})
    assert r.status_code == 200 and r.json()["assigned_admin_user_id"] == manager_id
    r = _post(client, admin_headers, second_restaurant, case.id, "priority",
              {"priority": "urgent", "expected_version": r.json()["version"]})
    assert r.json()["priority"] == "urgent"
    kinds = [(e["event_type"], e["to_value"]) for e in r.json()["events"]]
    assert ("priority", "urgent") in kinds and any(k == "assignment" and v for k, v in kinds)
    mine = client.get(f"/admin/restaurant/{second_restaurant}/support/cases?assigned={manager_id}",
                      headers=admin_headers).json()
    assert [c["id"] for c in mine] == [case.id]


# --- Messages and delivery ----------------------------------------------------------------------

def test_internal_notes_are_never_delivered(client, admin_headers, db, second_restaurant, outbox):
    case = _seed_case(db, second_restaurant, email="cust@example.com")
    r = _post(client, admin_headers, second_restaurant, case.id, "messages",
              {"kind": "internal_note", "body": "Do not refund this person"})
    assert r.status_code == 200
    note = [m for m in r.json()["messages"] if m["kind"] == "internal_note"][0]
    assert note["delivery_status"] is None and outbox == []
    assert db.query(models.AuditEvent).filter_by(action="support.note_added").count() >= 1
    audit_text = json.dumps([a.details for a in db.query(models.AuditEvent).filter(
        models.AuditEvent.action.like("support.%")).all()])
    assert "Do not refund" not in audit_text                         # bodies never in the audit log


def test_web_reply_is_emailed_once_and_reported_truthfully(client, admin_headers, db, second_restaurant, outbox):
    case = _seed_case(db, second_restaurant, email="cust@example.com")
    r = _post(client, admin_headers, second_restaurant, case.id, "messages",
              {"kind": "staff_reply", "body": "We're sorry — please come back on us."})
    msg_id = [m for m in r.json()["messages"] if m["kind"] == "staff_reply"][0]["id"]
    db.expire_all()
    msg = db.get(models.SupportCaseMessage, msg_id)
    assert (msg.delivery_status, msg.delivery_channel) == ("sent", "email") and msg.delivered_at
    [mail] = [e for e in outbox if e["to"] == "cust@example.com"]
    assert f"SC-{case.id}" in mail["subject"] and "please come back on us" in mail["text"]
    support.deliver_message_task(msg_id)                              # replayed: nothing more
    assert len([e for e in outbox if e["to"] == "cust@example.com"]) == 1


@pytest.mark.parametrize("setup, expected", [
    ("no_email", "not_sent_no_contact"), ("email_off", "not_sent_email_unavailable"), ("email_fails", "failed"),
])
def test_undelivered_replies_are_never_reported_as_sent(client, monkeypatch, admin_headers, db, second_restaurant,
                                                        outbox, no_wait, setup, expected):
    case = _seed_case(db, second_restaurant, email=None if setup == "no_email" else "cust@example.com")
    if setup == "email_off":
        monkeypatch.setattr(config, "RESEND_API_KEY", "")
    if setup == "email_fails":
        def down(**kwargs):
            raise email_client.EmailPermanentError("rejected", "http_422")
        monkeypatch.setattr(email_client, "send_email", down)
    r = _post(client, admin_headers, second_restaurant, case.id, "messages", {"kind": "staff_reply", "body": "Hi"})
    msg = [m for m in r.json()["messages"] if m["kind"] == "staff_reply"][0]
    db.expire_all()
    stored = db.get(models.SupportCaseMessage, msg["id"])
    assert stored.delivery_status == expected and stored.delivered_at is None


def _whatsapp_case(db, second_restaurant, whatsapp_number, hours_since_customer):
    n = next(_ids)
    whatsapp_number(second_restaurant, phone_number_id=f"10000000043{n:05d}", display_phone_number=f"+1555043{n:04d}")
    return _seed_case(db, second_restaurant, channel="whatsapp", external_id=f"+4479120{n:05d}",
                      phone=f"+4479120{n:05d}", user_message_at=_now() - timedelta(hours=hours_since_customer))


def test_whatsapp_reply_inside_the_24_hour_window_is_sent(client, monkeypatch, admin_headers, db,
                                                          second_restaurant, whatsapp_number, outbox):
    replies = wa._stub_send_ok(monkeypatch)
    case = _whatsapp_case(db, second_restaurant, whatsapp_number, hours_since_customer=23)
    detail = client.get(f"/admin/restaurant/{second_restaurant}/support/cases/{case.id}", headers=admin_headers)
    assert detail.json()["whatsapp_window_open"] is True
    _post(client, admin_headers, second_restaurant, case.id, "messages", {"kind": "staff_reply", "body": "On it!"})
    assert len(replies) == 1 and replies[0][1] == case.customer_phone and "On it!" in replies[0][2]
    db.expire_all()
    msg = db.query(models.SupportCaseMessage).filter_by(case_id=case.id, kind="staff_reply").one()
    assert (msg.delivery_status, msg.delivery_channel) == ("sent", "whatsapp")


def test_whatsapp_reply_outside_the_window_is_not_sent(client, monkeypatch, admin_headers, db, second_restaurant,
                                                       whatsapp_number, outbox):
    replies = wa._stub_send_ok(monkeypatch)
    case = _whatsapp_case(db, second_restaurant, whatsapp_number, hours_since_customer=25)
    detail = client.get(f"/admin/restaurant/{second_restaurant}/support/cases/{case.id}", headers=admin_headers)
    assert detail.json()["whatsapp_window_open"] is False
    _post(client, admin_headers, second_restaurant, case.id, "messages", {"kind": "staff_reply", "body": "Late"})
    assert replies == []
    db.expire_all()
    msg = db.query(models.SupportCaseMessage).filter_by(case_id=case.id, kind="staff_reply").one()
    assert msg.delivery_status == "not_sent_whatsapp_window" and msg.delivered_at is None


def test_whatsapp_send_failure_is_retried_once_then_reported(client, monkeypatch, admin_headers, db,
                                                             second_restaurant, whatsapp_number, outbox, no_wait):
    attempts = []

    def fail(*args, **kwargs):
        attempts.append(args)
        raise whatsapp_client.WhatsAppSendError("down")

    monkeypatch.setattr(whatsapp_client, "send_text_message", fail)
    case = _whatsapp_case(db, second_restaurant, whatsapp_number, hours_since_customer=1)
    _post(client, admin_headers, second_restaurant, case.id, "messages", {"kind": "staff_reply", "body": "Hi"})
    assert len(attempts) == support.WHATSAPP_ATTEMPTS == 2
    db.expire_all()
    assert db.query(models.SupportCaseMessage).filter_by(case_id=case.id).one().delivery_status == "failed"


def test_resolving_sends_the_customer_an_update_and_clears_needs_attention(client, admin_headers, db,
                                                                           second_restaurant, outbox):
    case = _seed_case(db, second_restaurant, email="cust@example.com")
    conv = db.get(models.Conversation, case.conversation_id)
    conv.needs_attention = True
    db.commit()
    r = _post(client, admin_headers, second_restaurant, case.id, "status",
              {"to_status": "resolved", "expected_version": case.version})
    update = [m for m in r.json()["messages"] if m["kind"] == "customer_update"][0]
    assert f"SC-{case.id} has been marked as resolved" in update["body"]
    assert any("marked as resolved" in e["text"] for e in outbox if e["to"] == "cust@example.com")
    db.expire_all()
    assert db.get(models.Conversation, conv.id).needs_attention is False


def test_resolving_from_needs_attention_resolves_the_case(client, admin_headers, db, second_restaurant, outbox):
    case = _seed_case(db, second_restaurant)
    conv = db.get(models.Conversation, case.conversation_id)
    conv.needs_attention = True
    db.commit()
    r = client.post(f"/admin/restaurant/{second_restaurant}/conversations/{conv.id}/resolve-handoff",
                    headers=admin_headers)
    assert r.status_code == 200
    db.expire_all()
    assert db.get(models.SupportCase, case.id).status == "resolved"


def test_closed_cases_take_no_more_replies(client, admin_headers, db, second_restaurant):
    case = _seed_case(db, second_restaurant, status="closed")
    r = _post(client, admin_headers, second_restaurant, case.id, "messages", {"kind": "staff_reply", "body": "x"})
    assert r.status_code == 409


def test_customer_controlled_text_is_stored_verbatim(client, monkeypatch, admin_headers, db, second_restaurant,
                                                     outbox):
    key = _widget(client, admin_headers, second_restaurant)
    evil = '<img src=x onerror="alert(1)"><script>alert(2)</script>'
    Gemini(monkeypatch, HANDOFF, _handoff_args(summary=evil, customer_name=evil))
    _widget_chat(client, key, evil)
    [case] = _cases(db, second_restaurant)
    body = client.get(f"/admin/restaurant/{second_restaurant}/support/cases/{case.id}", headers=admin_headers).json()
    assert body["initial_message"] == evil and body["customer_name"] == " ".join(evil.split())
    # Rendering is escaped in the browser (tests/test_support_inbox_browser.py).


# --- Permissions and tenancy ------------------------------------------------------------------------

@pytest.mark.parametrize("role", ["owner", "manager", "front_desk"])
def test_customer_facing_roles_can_work_cases(staff, db, second_restaurant, role, outbox):
    case = _seed_case(db, second_restaurant)
    c, _ = staff(second_restaurant, role)
    assert c.get(f"/admin/restaurant/{second_restaurant}/support/cases").status_code == 200
    assert _post(c, {}, second_restaurant, case.id, "status", {"to_status": "open", "expected_version": 1}
                 ).status_code == 200
    assert _post(c, {}, second_restaurant, case.id, "messages", {"kind": "internal_note", "body": "ok"}
                 ).status_code == 200


@pytest.mark.parametrize("role", ["kitchen_staff", "waiter", "accountant"])
def test_other_roles_have_no_access(staff, db, second_restaurant, role):
    case = _seed_case(db, second_restaurant)
    c, _ = staff(second_restaurant, role)
    base = f"/admin/restaurant/{second_restaurant}/support"
    assert c.get(f"{base}/cases").status_code == 403
    assert c.get(f"{base}/cases/{case.id}").status_code == 403
    assert c.get(f"{base}/staff").status_code == 403
    assert _post(c, {}, second_restaurant, case.id, "status", {"to_status": "open", "expected_version": 1}
                 ).status_code == 403


def test_platform_support_is_read_only(staff, db, second_restaurant):
    case = _seed_case(db, second_restaurant)
    c, _ = staff(second_restaurant, platform_role="support_admin")
    assert c.get(f"/admin/restaurant/{second_restaurant}/support/cases/{case.id}").status_code == 200
    for action, payload in (("status", {"to_status": "open", "expected_version": 1}),
                            ("assign", {"admin_user_id": None, "expected_version": 1}),
                            ("priority", {"priority": "low", "expected_version": 1}),
                            ("messages", {"kind": "internal_note", "body": "x"})):
        assert _post(c, {}, second_restaurant, case.id, action, payload).status_code == 403, action


def test_unauthenticated_and_csrf_less_requests_are_refused(client, staff, db, second_restaurant):
    case = _seed_case(db, second_restaurant)
    assert client.get(f"/admin/restaurant/{second_restaurant}/support/cases").status_code == 401
    assert _post(client, {}, second_restaurant, case.id, "status",
                 {"to_status": "open", "expected_version": 1}).status_code == 401
    c, _ = staff(second_restaurant, "owner")
    del c.headers["X-CSRF-Token"]
    assert _post(c, {}, second_restaurant, case.id, "status",
                 {"to_status": "open", "expected_version": 1}).status_code == 403
    db.expire_all()
    assert db.get(models.SupportCase, case.id).status == "new"


def test_another_restaurants_cases_are_invisible(client, admin_headers, staff, db, second_restaurant):
    case = _seed_case(db, second_restaurant)
    other = t8._new_restaurant(client, admin_headers, "Support Neighbour")
    c, _ = staff(other, "owner")
    mine = f"/admin/restaurant/{second_restaurant}/support"
    theirs = f"/admin/restaurant/{other}/support"
    assert c.get(f"{mine}/cases").status_code == 404
    assert c.get(f"{mine}/cases/{case.id}").status_code == 404
    assert c.get(f"{theirs}/cases/{case.id}").status_code == 404              # forged path
    for action, payload in (("status", {"to_status": "open", "expected_version": 1}),
                            ("messages", {"kind": "staff_reply", "body": "x"})):
        assert _post(c, {}, other, case.id, action, payload).status_code == 404
        assert _post(c, {}, second_restaurant, case.id, action, payload).status_code == 404
    assert c.get(f"{theirs}/cases").json() == []
    db.expire_all()
    stored = db.get(models.SupportCase, case.id)
    assert stored.status == "new"
    assert [m.kind for m in stored.messages if m.kind != "customer"] == []   # the outsider's reply was never stored


# --- Existing features still work alongside support ----------------------------------------------

def test_bookings_and_orders_still_work_with_support_tools(client, monkeypatch, admin_headers, db,
                                                          second_restaurant, outbox):
    owner = t8._staff(second_restaurant, "owner")
    r = client.post(f"/admin/restaurant/{second_restaurant}/widget-config", headers=admin_headers,
                    json={"is_active": True, "ordering_enabled": True})
    key = r.json()["widget_key"]
    db.add(models.MenuItem(restaurant_id=second_restaurant, category="Mains", name="Pie", price=9.0))
    db.commit()
    gemini = Gemini(monkeypatch, llm.BOOKING_TOOL_NAME, t8._args(customer="Support Era Booking"), reply="Booked!")
    assert _widget_chat(client, key, "table please")[0].json()["reply"] == "Booked!"
    assert {llm.BOOKING_TOOL_NAME, orders.PLACE_ORDER_TOOL, HANDOFF, CHECK} <= gemini.declared()
    assert gemini.results[0]["status"] == "confirmed" and [e["to"] for e in outbox.staff()] == [owner]
    gemini = Gemini(monkeypatch, orders.PLACE_ORDER_TOOL,
                    {"customer_name": "Pat", "phone": "07700 900321", "items": [{"item": "Pie", "quantity": 1}]})
    _widget_chat(client, key, "order a pie")
    assert gemini.results[0]["status"] == "received"
    assert _cases(db, second_restaurant) == []                       # no support case for normal business
