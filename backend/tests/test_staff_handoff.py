"""
Receptionist Task 4 — human staff handoff.

The AI can call request_staff_handoff (web chat + website widget only).
The conversation is flagged for staff, verified staff are emailed at most
once per open handoff, and the model is told exactly what it may claim.
Staff list and resolve handoffs through the authenticated admin API.

Gemini is replaced by a fake; email_client.send_email (the final network
send) is replaced by a recorder, so no real email is ever sent.
"""

import logging
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app import config, email_client, llm, models, staff_handoff
from app.main import app
from phase1_support import create_password_user, login, unique_email

PASSWORD = "staff handoff passphrase"
HANDOFF = staff_handoff.HANDOFF_TOOL_NAME


# --- Fakes -----------------------------------------------------------------

def _response(text=None, calls=None):
    return SimpleNamespace(text=text, function_calls=calls or [],
                           candidates=[SimpleNamespace(content=SimpleNamespace(role="model", parts=[]))])


class FakeGemini:
    """First call: optionally a tool call. Later calls: `final_text`.
    Records every call's config and the tool result sent back."""

    def __init__(self, monkeypatch, call_name=None, args=None, final_text="Thanks, noted.", fail_second=False):
        self.configs, self.tool_results = [], []
        self.call_name, self.args, self.final_text, self.fail_second = call_name, args, final_text, fail_second
        monkeypatch.setattr(llm.client.models, "generate_content", self)

    def __call__(self, model, contents, config):
        self.configs.append(config)
        if len(self.configs) == 1 and self.call_name:
            return _response(calls=[SimpleNamespace(name=self.call_name, args=self.args)])
        if self.fail_second:
            raise RuntimeError("simulated Gemini failure")
        part = contents[-1].parts[0]
        if getattr(part, "function_response", None) is not None:
            self.tool_results.append(dict(part.function_response.response))
        return _response(text=self.final_text)

    def declared(self, i=0):
        return {d.name for t in (self.configs[i].tools or []) for d in t.function_declarations}


def _handoff_args(reason="complaint", summary="Customer says their order was cold and wants a manager."):
    return {"reason": reason, "summary": summary}


@pytest.fixture()
def outbox(monkeypatch):
    monkeypatch.setattr(config, "RESEND_API_KEY", "re_test_0000000000000000000000")
    monkeypatch.setattr(config, "EMAIL_FROM", "alerts@example.test")
    sent = []

    def fake_send_email(*, to_email, subject, text, log_label, idempotency_key=None):
        sent.append({"to": to_email, "subject": subject, "text": text, "key": idempotency_key})
        return "msg_test"

    monkeypatch.setattr(email_client, "send_email", fake_send_email)
    return sent


def _staff(db, restaurant_id, role="owner", **kwargs):
    email = unique_email(role)
    create_password_user(db, email, PASSWORD, restaurant_roles=[(restaurant_id, role)], **kwargs)
    return email


def _widget_key(client, admin_headers, restaurant_id):
    r = client.post(f"/admin/restaurant/{restaurant_id}/widget-config",
                    json={"is_active": True}, headers=admin_headers)
    assert r.status_code == 201, r.text
    return r.json()["widget_key"]


def _widget_chat(client, key, message="I want to complain", token=None):
    headers = {"X-Conversation-Token": token} if token else {}
    return client.post(f"/widget/{key}/chat", json={"message": message}, headers=headers)


def _conversation(db, token):
    db.expire_all()
    return db.query(models.Conversation).filter_by(public_token=token).one()


def _signed_in(email):
    c = TestClient(app, base_url="https://testserver")
    c.__enter__()
    r = login(c, email, PASSWORD)
    assert r.status_code == 200, r.text
    c.headers["X-CSRF-Token"] = r.json()["csrf_token"]
    return c


@pytest.fixture()
def sessions():
    opened = []

    def make(email):
        c = _signed_in(email)
        opened.append(c)
        return c

    yield make
    for c in opened:
        c.__exit__(None, None, None)


# --- Successful handoff ----------------------------------------------------

def test_widget_handoff_flags_conversation_and_emails_verified_staff(
    client, monkeypatch, admin_headers, second_restaurant, db, outbox
):
    owner = _staff(db, second_restaurant, "owner")
    key = _widget_key(client, admin_headers, second_restaurant)
    gemini = FakeGemini(monkeypatch, HANDOFF, _handoff_args(), final_text="I've let the team know.")

    response = _widget_chat(client, key, "My food was cold, I want a manager")

    assert response.status_code == 200 and response.json() == {"reply": "I've let the team know."}
    assert HANDOFF in gemini.declared()
    conv = _conversation(db, response.headers["X-Conversation-Token"])
    assert conv.restaurant_id == second_restaurant and conv.needs_attention is True
    assert conv.handoff_reason == "complaint"
    assert conv.handoff_summary == "Customer says their order was cold and wants a manager."
    assert conv.handoff_requested_at is not None and conv.handoff_count == 1
    assert conv.handoff_email_status == "sent"
    # The model was told staff WERE notified (email scheduled).
    case = db.query(models.SupportCase).filter_by(conversation_id=conv.id).one()   # Task 13
    assert gemini.tool_results == [{"status": "handed_off", "staff_alerted": "email",
                                    "support_reference": f"SC-{case.id}",
                                    "what_to_tell_the_customer": staff_handoff._SAY_EMAIL}]
    # One email, to the verified owner only, with no customer content.
    assert [e["to"] for e in outbox] == [owner]
    email = outbox[0]
    restaurant = db.get(models.Restaurant, second_restaurant)
    assert email["subject"] == f"Customer needs attention at {restaurant.name}"
    assert f"#{conv.id} (widget)" in email["text"] and "Complaint" in email["text"]
    assert "cold" not in email["text"] and "manager" not in email["text"]
    assert email["key"] == staff_handoff.notification_idempotency_key(conv, owner)
    # The persisted assistant turn is marked as a tool turn.
    assert conv.messages[-1].triggered_tool_call is True


def test_demo_chat_handoff_works_for_the_demo_restaurant(client, monkeypatch, second_restaurant, db, outbox):
    monkeypatch.setattr(config, "DEMO_CHAT_RESTAURANT_ID", second_restaurant)
    manager = _staff(db, second_restaurant, "manager")
    FakeGemini(monkeypatch, HANDOFF, _handoff_args("customer_requested_human", "Wants to talk to a person."))

    response = client.post("/chat", json={"message": "Can I talk to a human?"})

    assert response.status_code == 200
    conv = _conversation(db, response.headers["X-Conversation-Token"])
    assert conv.needs_attention and conv.channel == "web"
    assert [e["to"] for e in outbox] == [manager]


def test_only_verified_staff_of_this_restaurant_with_conversation_access_are_emailed(
    client, monkeypatch, admin_headers, second_restaurant, db, outbox
):
    wanted = {_staff(db, second_restaurant, "owner"), _staff(db, second_restaurant, "manager"),
              _staff(db, second_restaurant, "front_desk")}
    _staff(db, second_restaurant, "kitchen_staff")
    _staff(db, second_restaurant, "waiter")
    _staff(db, second_restaurant, "accountant")
    _staff(db, second_restaurant, "owner", is_active=False)          # deactivated
    _staff(db, 1, "owner")                                           # another restaurant
    never_activated = unique_email("pending")
    create_password_user(db, never_activated, PASSWORD, restaurant_roles=[(second_restaurant, "owner")])
    user = db.query(models.AdminUser).filter_by(email=never_activated).one()
    user.password_hash = None                                         # never set a password
    db.commit()
    key = _widget_key(client, admin_headers, second_restaurant)
    FakeGemini(monkeypatch, HANDOFF, _handoff_args())

    assert _widget_chat(client, key).status_code == 200

    assert {e["to"] for e in outbox} == wanted and len(outbox) == 3


def test_platform_admins_are_never_recipients(db, second_restaurant):
    _staff(db, second_restaurant, "owner", platform_role="support_admin")
    assert staff_handoff.verified_staff_recipients(db, second_restaurant) == []


# --- No recipient / not configured: dashboard only, and the model is told so ---

def test_no_verified_recipient_flags_for_dashboard_and_claims_no_notification(
    client, monkeypatch, admin_headers, second_restaurant, db, outbox
):
    key = _widget_key(client, admin_headers, second_restaurant)
    gemini = FakeGemini(monkeypatch, HANDOFF, _handoff_args("allergy_or_safety", "Possible nut allergy question."))

    response = _widget_chat(client, key)

    conv = _conversation(db, response.headers["X-Conversation-Token"])
    assert conv.needs_attention and conv.handoff_email_status == "no_verified_recipient"
    assert outbox == []
    assert gemini.tool_results[0]["staff_alerted"] == "dashboard"
    assert "do NOT say anyone has been notified" in gemini.tool_results[0]["what_to_tell_the_customer"]


def test_email_not_configured_flags_for_dashboard(client, monkeypatch, admin_headers, second_restaurant, db, outbox):
    _staff(db, second_restaurant, "owner")
    monkeypatch.setattr(config, "RESEND_API_KEY", "")
    key = _widget_key(client, admin_headers, second_restaurant)
    gemini = FakeGemini(monkeypatch, HANDOFF, _handoff_args())

    response = _widget_chat(client, key)

    conv = _conversation(db, response.headers["X-Conversation-Token"])
    assert conv.needs_attention and conv.handoff_email_status == "not_configured"
    assert outbox == [] and gemini.tool_results[0]["staff_alerted"] == "dashboard"


# --- Duplicates and abuse bounds ---

def test_repeated_requests_in_one_conversation_send_one_email_until_resolved(
    client, monkeypatch, admin_headers, second_restaurant, db, outbox
):
    owner = _staff(db, second_restaurant, "owner")
    key = _widget_key(client, admin_headers, second_restaurant)
    FakeGemini(monkeypatch, HANDOFF, _handoff_args())
    token = _widget_chat(client, key).headers["X-Conversation-Token"]

    for _ in range(3):
        gemini = FakeGemini(monkeypatch, HANDOFF, _handoff_args(summary="Still waiting!"))
        assert _widget_chat(client, key, "Hello?? anyone?", token=token).status_code == 200
        assert gemini.tool_results[0]["status"] == "already_flagged"
        assert gemini.tool_results[0]["staff_alerted"] == "email"
    assert len(outbox) == 1
    conv = _conversation(db, token)
    assert conv.handoff_count == 1 and conv.handoff_summary.startswith("Customer says")

    # Staff resolve it; a NEW problem later is a new handoff with a new key.
    r = client.post(f"/admin/restaurant/{second_restaurant}/conversations/{conv.id}/resolve-handoff",
                    headers=admin_headers)
    assert r.status_code == 200 and r.json()["needs_attention"] is False
    FakeGemini(monkeypatch, HANDOFF, _handoff_args("other", "New issue with the bill."))
    assert _widget_chat(client, key, "Now the bill is wrong", token=token).status_code == 200
    assert [e["to"] for e in outbox] == [owner, owner]
    assert outbox[0]["key"] != outbox[1]["key"]
    assert _conversation(db, token).handoff_count == 2


def test_emails_per_restaurant_are_capped_per_hour(client, monkeypatch, admin_headers, second_restaurant, db, outbox):
    monkeypatch.setattr(staff_handoff, "MAX_HANDOFF_EMAILS_PER_RESTAURANT_PER_HOUR", 2)
    _staff(db, second_restaurant, "owner")
    key = _widget_key(client, admin_headers, second_restaurant)
    statuses = []
    for _ in range(4):   # four separate conversations
        gemini = FakeGemini(monkeypatch, HANDOFF, _handoff_args())
        token = _widget_chat(client, key).headers["X-Conversation-Token"]
        statuses.append((_conversation(db, token).handoff_email_status, gemini.tool_results[0]["staff_alerted"]))
    assert statuses == [("sent", "email"), ("sent", "email"),
                        ("rate_limited", "dashboard"), ("rate_limited", "dashboard")]
    assert len(outbox) == 2


def test_notification_task_is_idempotent(client, monkeypatch, admin_headers, second_restaurant, db, outbox):
    _staff(db, second_restaurant, "owner")
    key = _widget_key(client, admin_headers, second_restaurant)
    FakeGemini(monkeypatch, HANDOFF, _handoff_args())
    conv = _conversation(db, _widget_chat(client, key).headers["X-Conversation-Token"])

    staff_handoff.send_handoff_notification_task(conv.id, conv.handoff_count)   # replayed task
    staff_handoff.send_handoff_notification_task(conv.id, conv.handoff_count + 5)  # stale/forged count
    assert len(outbox) == 1


# --- Failures ---

def test_email_failure_keeps_the_handoff_and_the_reply(client, monkeypatch, admin_headers, second_restaurant, db, outbox):
    _staff(db, second_restaurant, "owner")

    def failing(**kwargs):
        raise email_client.EmailSendError("simulated provider outage")

    monkeypatch.setattr(email_client, "send_email", failing)
    key = _widget_key(client, admin_headers, second_restaurant)
    FakeGemini(monkeypatch, HANDOFF, _handoff_args(), final_text="I've let the team know.")

    response = _widget_chat(client, key)

    assert response.status_code == 200 and response.json()["reply"] == "I've let the team know."
    conv = _conversation(db, response.headers["X-Conversation-Token"])
    assert conv.needs_attention and conv.handoff_email_status == "failed"   # visible to staff


def test_one_failing_recipient_does_not_block_the_others(
    client, monkeypatch, admin_headers, second_restaurant, db, outbox
):
    bad = _staff(db, second_restaurant, "owner")
    good = _staff(db, second_restaurant, "manager")
    recorder = email_client.send_email

    def flaky(**kwargs):
        if kwargs["to_email"] == bad:
            raise RuntimeError("simulated bounce")
        return recorder(**kwargs)

    monkeypatch.setattr(email_client, "send_email", flaky)
    key = _widget_key(client, admin_headers, second_restaurant)
    FakeGemini(monkeypatch, HANDOFF, _handoff_args())
    token = _widget_chat(client, key).headers["X-Conversation-Token"]
    assert [e["to"] for e in outbox] == [good]
    assert _conversation(db, token).handoff_email_status == "sent"


def test_reply_failure_records_no_handoff_and_sends_nothing(
    client, monkeypatch, admin_headers, second_restaurant, db, outbox
):
    """If the customer never gets the reply, nothing was claimed, so
    nothing is flagged or emailed."""
    _staff(db, second_restaurant, "owner")
    key = _widget_key(client, admin_headers, second_restaurant)
    FakeGemini(monkeypatch, HANDOFF, _handoff_args(), fail_second=True)

    assert _widget_chat(client, key).status_code == 500

    db.expire_all()
    assert db.query(models.Conversation).filter_by(restaurant_id=second_restaurant, needs_attention=True).count() == 0
    assert outbox == []


@pytest.mark.parametrize("args", [
    {"reason": "refund_now", "summary": "Give me money"},
    {"reason": "complaint", "summary": "   "},
    {"reason": "complaint"},
    {},
])
def test_invalid_tool_arguments_are_rejected_and_not_flagged(
    client, monkeypatch, admin_headers, second_restaurant, db, outbox, args
):
    _staff(db, second_restaurant, "owner")
    key = _widget_key(client, admin_headers, second_restaurant)
    gemini = FakeGemini(monkeypatch, HANDOFF, args)

    response = _widget_chat(client, key)

    assert response.status_code == 200
    assert gemini.tool_results[0]["status"] == "rejected"
    assert _conversation(db, response.headers["X-Conversation-Token"]).needs_attention is False
    assert outbox == []


def test_summary_is_single_line_and_bounded(client, monkeypatch, admin_headers, second_restaurant, db, outbox):
    key = _widget_key(client, admin_headers, second_restaurant)
    FakeGemini(monkeypatch, HANDOFF, _handoff_args(summary="Line one\r\nLine\ttwo " + "x" * 900))
    conv = _conversation(db, _widget_chat(client, key).headers["X-Conversation-Token"])
    assert conv.handoff_summary.startswith("Line one Line two x")
    assert len(conv.handoff_summary) == staff_handoff.SUMMARY_MAX_LENGTH and "\n" not in conv.handoff_summary


# --- Normal conversations and other channels are unchanged ---

def test_normal_conversation_is_not_flagged(client, monkeypatch, admin_headers, second_restaurant, db, outbox):
    _staff(db, second_restaurant, "owner")
    key = _widget_key(client, admin_headers, second_restaurant)
    gemini = FakeGemini(monkeypatch, final_text="We open at noon.")
    response = _widget_chat(client, key, "When do you open?")
    assert response.status_code == 200 and response.json()["reply"] == "We open at noon."
    conv = _conversation(db, response.headers["X-Conversation-Token"])
    assert conv.needs_attention is False and conv.handoff_email_status is None
    assert gemini.tool_results == [] and outbox == []


def test_prompt_without_handoff_tool_is_the_original_and_never_mentions_it(monkeypatch):
    """WhatsApp (and any caller without a handoff handler): no handoff
    tool, and the original rules 2 and 5 text."""
    gemini = FakeGemini(monkeypatch, final_text="Hiya!")
    llm.generate_reply("hi", [], "DATA", book_tool_handler=lambda a: {})
    prompt = gemini.configs[0].system_instruction
    assert HANDOFF not in gemini.declared() and HANDOFF not in prompt
    assert llm._LEGACY_UNKNOWN_INFO_RULE in prompt and llm._LEGACY_ESCALATION_RULE in prompt


def test_prompt_with_handoff_tool_forbids_false_claims_and_promises(monkeypatch):
    gemini = FakeGemini(monkeypatch, final_text="Hiya!")
    llm.generate_reply("hi", [], "DATA", handoff_tool_handler=lambda a: {})
    prompt = gemini.configs[0].system_instruction
    assert gemini.declared() == {HANDOFF}
    assert llm._LEGACY_ESCALATION_RULE not in prompt
    assert "never that anyone was notified" in prompt
    assert "Never promise or approve refunds, compensation" in prompt
    assert "call 999" in prompt


def test_handoff_call_without_a_handoff_handler_is_rejected(monkeypatch):
    gemini = FakeGemini(monkeypatch, HANDOFF, _handoff_args())
    llm.generate_reply("help", [], "DATA", book_tool_handler=lambda a: {"status": "confirmed"})
    assert gemini.tool_results == [{"status": "rejected", "reason": "Unknown tool requested."}]


def test_whatsapp_now_offers_the_handoff_tool():
    """Task 4 deliberately left WhatsApp without a handoff; Receptionist Task 13
    added it (with support cases), so the WhatsApp prompt no longer promises
    a follow-up nobody receives. Behaviour: tests/test_support_cases.py."""
    import inspect
    from app import whatsapp_processing
    assert "handoff_tool_handler=make_handoff_tool_handler(" in inspect.getsource(whatsapp_processing)


# --- Admin visibility, RBAC and tenant isolation ---

def _flag(client, monkeypatch, admin_headers, restaurant_id):
    key = _widget_key(client, admin_headers, restaurant_id)
    FakeGemini(monkeypatch, HANDOFF, _handoff_args())
    token = _widget_chat(client, key).headers["X-Conversation-Token"]
    FakeGemini(monkeypatch, final_text="Hi!")
    _widget_chat(client, key, "just a question")   # a normal conversation alongside
    return token


def test_staff_list_only_their_restaurants_open_handoffs(
    client, monkeypatch, admin_headers, second_restaurant, db, outbox, sessions
):
    token = _flag(client, monkeypatch, admin_headers, second_restaurant)
    conv = _conversation(db, token)
    front_desk = sessions(_staff(db, second_restaurant, "front_desk"))

    r = front_desk.get(f"/admin/restaurant/{second_restaurant}/conversations?needs_attention=true")
    assert r.status_code == 200
    body = r.json()
    assert [c["id"] for c in body] == [conv.id]
    assert body[0]["needs_attention"] is True and body[0]["handoff_reason"] == "complaint"
    assert "public_token" not in body[0]
    everything = front_desk.get(f"/admin/restaurant/{second_restaurant}/conversations").json()
    assert len(everything) == 2
    calm = front_desk.get(f"/admin/restaurant/{second_restaurant}/conversations?needs_attention=false").json()
    assert conv.id not in [c["id"] for c in calm]


def test_unauthenticated_and_unpermitted_access_is_refused(
    client, monkeypatch, admin_headers, second_restaurant, db, outbox, sessions
):
    conv = _conversation(db, _flag(client, monkeypatch, admin_headers, second_restaurant))
    base = f"/admin/restaurant/{second_restaurant}/conversations"
    assert client.get(f"{base}?needs_attention=true").status_code == 401
    assert client.post(f"{base}/{conv.id}/resolve-handoff").status_code == 401

    kitchen = sessions(_staff(db, second_restaurant, "kitchen_staff"))
    assert kitchen.get(f"{base}?needs_attention=true").status_code == 403
    assert kitchen.post(f"{base}/{conv.id}/resolve-handoff").status_code == 403

    support = sessions(_support_admin(db))   # platform support: read-only everywhere
    assert support.get(f"{base}?needs_attention=true").status_code == 200      # read-only support may view
    assert support.post(f"{base}/{conv.id}/resolve-handoff").status_code == 403  # but not change
    assert _conversation(db, conv.public_token).needs_attention is True


def _support_admin(db):
    email = unique_email("support")
    create_password_user(db, email, PASSWORD, platform_role="support_admin")
    return email


def test_cross_tenant_access_is_indistinguishable_from_missing(
    client, monkeypatch, admin_headers, second_restaurant, db, outbox, sessions
):
    conv = _conversation(db, _flag(client, monkeypatch, admin_headers, second_restaurant))
    other = client.post("/admin/platform/restaurants",
                        json={"name": "Other Bistro", "address": "2 B St", "phone": "0200", "email": "o@example.com"},
                        headers=admin_headers).json()["restaurant"]["id"]
    outsider = sessions(_staff(db, other, "owner"))

    assert outsider.get(f"/admin/restaurant/{second_restaurant}/conversations?needs_attention=true").status_code == 404
    assert outsider.post(
        f"/admin/restaurant/{second_restaurant}/conversations/{conv.id}/resolve-handoff").status_code == 404
    # Forging the conversation under the outsider's own restaurant id: still 404.
    assert outsider.post(f"/admin/restaurant/{other}/conversations/{conv.id}/resolve-handoff").status_code == 404
    assert outsider.get(f"/admin/restaurant/{other}/conversations?needs_attention=true").json() == []
    assert _conversation(db, conv.public_token).needs_attention is True


def test_resolve_is_audited_idempotent_and_needs_csrf(
    client, monkeypatch, admin_headers, second_restaurant, db, outbox, sessions
):
    conv = _conversation(db, _flag(client, monkeypatch, admin_headers, second_restaurant))
    manager_email = _staff(db, second_restaurant, "manager")
    manager = sessions(manager_email)
    url = f"/admin/restaurant/{second_restaurant}/conversations/{conv.id}/resolve-handoff"

    no_csrf = TestClient(app, base_url="https://testserver")
    with no_csrf:
        assert login(no_csrf, manager_email, PASSWORD).status_code == 200
        assert no_csrf.post(url).status_code == 403
    assert _conversation(db, conv.public_token).needs_attention is True

    first = manager.post(url)
    assert first.status_code == 200 and first.json()["needs_attention"] is False
    assert first.json()["handoff_resolved_at"] is not None
    again = manager.post(url)
    assert again.status_code == 200 and again.json()["handoff_resolved_at"] == first.json()["handoff_resolved_at"]
    db.expire_all()
    events = db.query(models.AuditEvent).filter_by(action="conversation.handoff_resolved",
                                                   restaurant_id=second_restaurant).all()
    assert len(events) == 1


def test_handoff_flow_logs_no_customer_content(client, monkeypatch, admin_headers, second_restaurant, db, outbox, caplog):
    owner = _staff(db, second_restaurant, "owner")
    key = _widget_key(client, admin_headers, second_restaurant)
    FakeGemini(monkeypatch, HANDOFF, _handoff_args(summary="Privacy probe summary text"))
    with caplog.at_level(logging.DEBUG):
        assert _widget_chat(client, key, "privacy probe customer message").status_code == 200
    logged = caplog.text
    assert "Privacy probe summary text" not in logged
    assert "privacy probe customer message" not in logged
    assert owner not in logged
