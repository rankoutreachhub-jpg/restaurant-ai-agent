"""
Receptionist Task 7 — booking-disabled honesty.

When a restaurant has online booking switched off (WidgetConfig.booking_enabled
False), the AI is given no booking tool AND a rule 4 that says so: it must
not claim or imply it can book, must not collect details as if booking,
points the customer to the restaurant's own phone/email, and doesn't
promise staff will arrange it. With booking on, the prompt and tool are
exactly as before. Gemini is replaced by a fake; no real email is sent.
"""

from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from app import config, llm, models
from app.routers import chat as chat_router
from app.routers import widget as widget_router

ORIGINAL_RULE_START = "4. Table bookings: you CAN take bookings directly in this conversation"
DISABLED_RULE_START = "4. Table bookings: online booking is NOT available in this conversation"
NOT_AVAILABLE = "Online booking is not available in this conversation. Nothing was booked."


class FakeGemini:
    def __init__(self, monkeypatch, booking_args=None, final_text="Sorry, I can't book here."):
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


def _args(customer="Honesty Test"):
    day = date.today() + timedelta(days=20)
    return {"customer_name": customer, "phone": "07700 900321", "email": "honesty@example.com",
            "booking_date": day.isoformat(), "booking_time": "13:00", "party_size": 2}


@pytest.fixture()
def emails(monkeypatch):
    sent = []
    monkeypatch.setattr(chat_router, "send_confirmation_email_task", lambda booking_id: sent.append(booking_id))
    monkeypatch.setattr(widget_router, "send_confirmation_email_task", lambda booking_id: sent.append(booking_id))
    return sent


def _widget_key(client, admin_headers, restaurant_id, booking_enabled):
    r = client.post(f"/admin/restaurant/{restaurant_id}/widget-config",
                    json={"is_active": True, "booking_enabled": booking_enabled}, headers=admin_headers)
    assert r.status_code == 201, r.text
    return r.json()["widget_key"]


def _bookings(db, restaurant_id, customer):
    db.expire_all()
    return db.query(models.Booking).filter_by(restaurant_id=restaurant_id, customer_name=customer).count()


# --- Prompt level ------------------------------------------------------------

def test_without_a_booking_tool_the_prompt_says_booking_is_unavailable(monkeypatch):
    gemini = FakeGemini(monkeypatch)
    llm.generate_reply("Can I book a table?", [], "DATA")
    assert DISABLED_RULE_START in gemini.prompt
    assert ORIGINAL_RULE_START not in gemini.prompt
    assert "using the\n   create_booking tool" not in gemini.prompt
    assert llm.BOOKING_TOOL_NAME not in gemini.declared()


def test_with_a_booking_tool_the_prompt_is_the_original(monkeypatch):
    gemini = FakeGemini(monkeypatch)
    llm.generate_reply("Can I book a table?", [], "DATA", book_tool_handler=lambda a: {})
    assert llm._BOOKING_ENABLED_RULE in gemini.prompt
    assert ORIGINAL_RULE_START in gemini.prompt and DISABLED_RULE_START not in gemini.prompt
    assert llm.BOOKING_TOOL_NAME in gemini.declared()


def test_disabled_rule_is_honest_and_reveals_no_internals():
    rule = llm._BOOKING_DISABLED_RULE
    for must in ("never say or imply that a table is booked, reserved, held or confirmed",
                 "don't collect a customer's name, phone number or email as if",
                 "phone number or email from RESTAURANT",
                 "Don't promise that anyone will contact them",
                 "not a reservation"):
        assert must in " ".join(rule.split()), must
    lowered = rule.lower()
    for internal in ("booking_enabled", "disabled", "setting", "widget", "config", "admin"):
        assert internal not in lowered, internal


def test_a_booking_attempt_without_the_tool_is_refused_plainly(monkeypatch):
    """Web channels always offer the staff-handoff tool, so with booking off
    the model still has tools — a create_booking call is refused with a
    plain reason, never presented as a booking."""
    gemini = FakeGemini(monkeypatch, booking_args=_args())
    reply = llm.generate_reply("Book me in", [], "DATA", handoff_tool_handler=lambda a: {})
    assert gemini.tool_results == [{"status": "rejected", "reason": NOT_AVAILABLE}]
    assert reply == "Sorry, I can't book here."


def test_other_unknown_tools_keep_the_generic_refusal(monkeypatch):
    calls = []

    def fake(model, contents, config):
        calls.append(contents)
        if len(calls) == 1:
            call = SimpleNamespace(name="delete_everything", args={})
            return SimpleNamespace(text=None, function_calls=[call],
                                   candidates=[SimpleNamespace(content=SimpleNamespace(role="model", parts=[]))])
        return SimpleNamespace(text="ok", function_calls=[],
                               candidates=[SimpleNamespace(content=SimpleNamespace(role="model", parts=[]))])

    monkeypatch.setattr(llm.client.models, "generate_content", fake)
    llm.generate_reply("hi", [], "DATA", book_tool_handler=lambda a: {})
    result = dict(calls[1][-1].parts[0].function_response.response)
    assert result == {"status": "rejected", "reason": "Unknown tool requested."}


# --- Website widget ----------------------------------------------------------

def test_widget_with_booking_off_is_honest_and_books_nothing(
    client, monkeypatch, admin_headers, second_restaurant, db, emails
):
    key = _widget_key(client, admin_headers, second_restaurant, booking_enabled=False)
    gemini = FakeGemini(monkeypatch, booking_args=_args("Widget Off"))

    response = client.post(f"/widget/{key}/chat", json={"message": "Table for 2 next Friday please"})

    assert response.status_code == 200
    assert DISABLED_RULE_START in gemini.prompt and ORIGINAL_RULE_START not in gemini.prompt
    assert llm.BOOKING_TOOL_NAME not in gemini.declared()
    assert gemini.tool_results == [{"status": "rejected", "reason": NOT_AVAILABLE}]
    assert _bookings(db, second_restaurant, "Widget Off") == 0
    assert emails == []


def test_widget_with_booking_on_books_exactly_as_before(
    client, monkeypatch, admin_headers, second_restaurant, db, emails
):
    key = _widget_key(client, admin_headers, second_restaurant, booking_enabled=True)
    gemini = FakeGemini(monkeypatch, booking_args=_args("Widget On"), final_text="You're booked in!")

    response = client.post(f"/widget/{key}/chat", json={"message": "Table for 2 please"})

    assert response.status_code == 200 and response.json()["reply"] == "You're booked in!"
    assert ORIGINAL_RULE_START in gemini.prompt and DISABLED_RULE_START not in gemini.prompt
    assert gemini.tool_results[0]["status"] == "confirmed"
    assert _bookings(db, second_restaurant, "Widget On") == 1
    assert len(emails) == 1


def test_booking_off_still_allows_a_staff_handoff(client, monkeypatch, admin_headers, second_restaurant):
    """Booking off removes only the booking tool and wording; the honest
    staff-handoff path (Task 4) stays available."""
    key = _widget_key(client, admin_headers, second_restaurant, booking_enabled=False)
    gemini = FakeGemini(monkeypatch)
    client.post(f"/widget/{key}/chat", json={"message": "I have a complaint"})
    assert gemini.declared() == {"request_staff_handoff"}
    assert DISABLED_RULE_START in gemini.prompt


def test_each_restaurant_gets_its_own_booking_wording(client, monkeypatch, admin_headers, second_restaurant):
    other = client.post("/admin/platform/restaurants", headers=admin_headers, json={
        "name": "Booking On Bistro", "address": "3 C St", "phone": "0300", "email": "c@example.com",
    }).json()["restaurant"]["id"]
    off_key = _widget_key(client, admin_headers, second_restaurant, booking_enabled=False)
    on_key = _widget_key(client, admin_headers, other, booking_enabled=True)

    off = FakeGemini(monkeypatch)
    client.post(f"/widget/{off_key}/chat", json={"message": "hi"})
    on = FakeGemini(monkeypatch)
    client.post(f"/widget/{on_key}/chat", json={"message": "hi"})

    assert DISABLED_RULE_START in off.prompt and llm.BOOKING_TOOL_NAME not in off.declared()
    assert ORIGINAL_RULE_START in on.prompt and llm.BOOKING_TOOL_NAME in on.declared()


# --- Demo /chat --------------------------------------------------------------

@pytest.mark.parametrize("enabled", [False, True])
def test_demo_chat_follows_the_restaurants_booking_switch(client, monkeypatch, db, emails, enabled):
    demo = config.DEMO_CHAT_RESTAURANT_ID
    widget_config = db.query(models.WidgetConfig).filter_by(restaurant_id=demo).one()
    widget_config.booking_enabled = enabled
    db.commit()
    try:
        gemini = FakeGemini(monkeypatch)
        assert client.post("/chat", json={"message": "Can I book?"}).status_code == 200
        if enabled:
            assert ORIGINAL_RULE_START in gemini.prompt and llm.BOOKING_TOOL_NAME in gemini.declared()
        else:
            assert DISABLED_RULE_START in gemini.prompt and llm.BOOKING_TOOL_NAME not in gemini.declared()
    finally:
        widget_config.booking_enabled = True
        db.commit()


# --- WhatsApp: unchanged (gap reported separately) ----------------------------

def test_whatsapp_still_always_offers_booking_with_the_original_wording():
    """WhatsApp passes a booking handler unconditionally (it does not read
    the widget's booking switch), so its prompt keeps the original rule 4.
    Locked in here so any future change to that is deliberate."""
    import inspect
    from app import whatsapp_processing
    source = inspect.getsource(whatsapp_processing)
    assert "book_tool_handler=make_booking_tool_handler(" in source
    assert "booking_enabled" not in source
