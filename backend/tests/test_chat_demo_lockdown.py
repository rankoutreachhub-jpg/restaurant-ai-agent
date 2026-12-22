"""
Receptionist Task 2 — the public demo chat (POST /chat) is locked to the
server-configured demo restaurant (DEMO_CHAT_RESTAURANT_ID).

  - A caller can never choose the restaurant: any other id gets the same
    generic 404 as a disabled demo, before any AI call, conversation,
    quota use, booking or email.
  - Unset DEMO_CHAT_RESTAURANT_ID disables /chat entirely.
  - The restaurant's own booking switch (WidgetConfig.booking_enabled) is
    honoured: with bookings off the AI is given no booking tool at all.
No real Gemini call or email is made (both are replaced).
"""

import os
import subprocess
import sys
import textwrap
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import config, models
from app import llm as llm_module
from app.routers import chat as chat_router

BACKEND_DIR = Path(__file__).resolve().parent.parent
NOT_FOUND = {"detail": "Not found"}


class FakeGemini:
    """Records every call; optionally answers the first with a booking call."""

    def __init__(self, monkeypatch, booking_args=None):
        self.calls = []
        self.booking_args = booking_args
        monkeypatch.setattr(llm_module.client.models, "generate_content", self)

    def __call__(self, model, contents, config):
        self.calls.append(config)
        if self.booking_args is not None and len(self.calls) == 1:
            call = SimpleNamespace(name="create_booking", args=self.booking_args)
            return SimpleNamespace(text=None, function_calls=[call],
                                   candidates=[SimpleNamespace(content=SimpleNamespace(role="model", parts=[]))])
        return SimpleNamespace(text="Hiya!", function_calls=[],
                               candidates=[SimpleNamespace(content=SimpleNamespace(role="model", parts=[]))])


def _declared(generate_config):
    """Names of the functions offered to the model on one Gemini call."""
    return {d.name for tool in (generate_config.tools or []) for d in tool.function_declarations}


@pytest.fixture()
def emails(monkeypatch):
    sent = []
    monkeypatch.setattr(chat_router, "send_confirmation_email_task", lambda booking_id: sent.append(booking_id))
    return sent


def _booking_args(customer="Demo Lockdown"):
    day = date.today() + timedelta(days=14)
    return {"customer_name": customer, "phone": "07700 900456", "email": "lockdown@example.com",
            "booking_date": day.isoformat(), "booking_time": "13:00", "party_size": 2}


def _open_every_day(db, restaurant_id):
    db.query(models.OpeningHours).filter_by(restaurant_id=restaurant_id).delete()
    for day in ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"):
        db.add(models.OpeningHours(restaurant_id=restaurant_id, day_of_week=day,
                                   open_time="12:00", close_time="22:00", is_closed=False))
    db.commit()


def _set_booking_enabled(db, restaurant_id, enabled):
    row = db.query(models.WidgetConfig).filter_by(restaurant_id=restaurant_id).one()
    row.booking_enabled = enabled
    db.commit()


def _counts(db, restaurant_id):
    db.expire_all()
    return (db.query(models.Conversation).filter_by(restaurant_id=restaurant_id).count(),
            db.query(models.Booking).filter_by(restaurant_id=restaurant_id).count())


def _chat(client, **body):
    return client.post("/chat", json={"message": "Hi, can I book?", **body})


# --- Only the designated demo restaurant ---

@pytest.mark.parametrize("requested", ["other_existing", 999_999, 1_000_000_000])
def test_any_other_restaurant_id_is_refused_before_anything_happens(
    client, monkeypatch, db, second_restaurant, emails, requested
):
    requested = second_restaurant if requested == "other_existing" else requested
    gemini = FakeGemini(monkeypatch, booking_args=_booking_args())
    before = _counts(db, second_restaurant)
    response = _chat(client, restaurant_id=requested)
    assert response.status_code == 404 and response.json() == NOT_FOUND
    assert "X-Conversation-Token" not in response.headers
    assert gemini.calls == []                      # no AI spend
    assert _counts(db, second_restaurant) == before  # no conversation (quota) or booking
    assert emails == []                            # no branded email


def test_unauthorized_attempts_never_use_another_restaurants_quota(client, monkeypatch, db, second_restaurant):
    FakeGemini(monkeypatch)
    before = _counts(db, second_restaurant)[0]
    for _ in range(5):
        assert _chat(client, restaurant_id=second_restaurant).status_code == 404
    assert _counts(db, second_restaurant)[0] == before


def test_omitted_or_matching_restaurant_id_serves_the_demo_restaurant(client, monkeypatch, db):
    gemini = FakeGemini(monkeypatch)
    before = _counts(db, config.DEMO_CHAT_RESTAURANT_ID)[0]
    for body in ({}, {"restaurant_id": config.DEMO_CHAT_RESTAURANT_ID}):
        response = _chat(client, **body)
        assert response.status_code == 200 and response.json() == {"reply": "Hiya!"}
        assert response.headers["X-Conversation-Token"]
    assert len(gemini.calls) == 2
    assert _counts(db, config.DEMO_CHAT_RESTAURANT_ID)[0] == before + 2


def test_resuming_with_a_token_still_works(client, monkeypatch):
    FakeGemini(monkeypatch)
    first = _chat(client)
    token = first.headers["X-Conversation-Token"]
    second = _chat(client, conversation_token=token)
    assert second.status_code == 200 and second.headers["X-Conversation-Token"] == token


def test_demo_disabled_when_not_configured(client, monkeypatch, db, emails):
    monkeypatch.setattr(config, "DEMO_CHAT_RESTAURANT_ID", None)
    gemini = FakeGemini(monkeypatch, booking_args=_booking_args())
    for body in ({}, {"restaurant_id": 1}):
        response = _chat(client, **body)
        assert response.status_code == 404 and response.json() == NOT_FOUND
    assert gemini.calls == [] and emails == []


def test_configured_but_missing_restaurant_is_a_safe_404(client, monkeypatch):
    monkeypatch.setattr(config, "DEMO_CHAT_RESTAURANT_ID", 987_654)
    gemini = FakeGemini(monkeypatch)
    response = _chat(client)
    assert response.status_code == 404 and response.json() == NOT_FOUND
    assert gemini.calls == []


def test_every_refusal_looks_identical(client, monkeypatch, second_restaurant):
    FakeGemini(monkeypatch)
    refusals = [_chat(client, restaurant_id=second_restaurant), _chat(client, restaurant_id=424_242)]
    monkeypatch.setattr(config, "DEMO_CHAT_RESTAURANT_ID", None)
    refusals.append(_chat(client))
    assert {(r.status_code, r.text) for r in refusals} == {(404, '{"detail":"Not found"}')}


def test_invalid_restaurant_id_values_are_rejected_by_validation(client, monkeypatch):
    gemini = FakeGemini(monkeypatch)
    for bad in (0, -1, "1; DROP TABLE restaurants"):
        assert _chat(client, restaurant_id=bad).status_code == 422
    assert gemini.calls == []


# --- Booking switch ---

def test_bookings_disabled_means_no_booking_tool_and_no_booking(client, monkeypatch, db, emails):
    demo = config.DEMO_CHAT_RESTAURANT_ID
    _open_every_day(db, demo)
    _set_booking_enabled(db, demo, False)
    gemini = FakeGemini(monkeypatch, booking_args=_booking_args("Should Not Book"))
    try:
        response = _chat(client)
        assert response.status_code == 200
        assert llm_module.BOOKING_TOOL_NAME not in _declared(gemini.calls[0])   # no booking tool offered
        db.expire_all()
        assert db.query(models.Booking).filter_by(customer_name="Should Not Book").count() == 0
        assert emails == []
    finally:
        _set_booking_enabled(db, demo, True)


def test_bookings_enabled_for_the_demo_restaurant(client, monkeypatch, db, emails):
    demo = config.DEMO_CHAT_RESTAURANT_ID
    _open_every_day(db, demo)
    _set_booking_enabled(db, demo, True)
    gemini = FakeGemini(monkeypatch, booking_args=_booking_args("Allowed Booking"))
    response = _chat(client)
    assert response.status_code == 200
    assert llm_module.BOOKING_TOOL_NAME in _declared(gemini.calls[0])   # booking tool offered
    db.expire_all()
    booking = db.query(models.Booking).filter_by(customer_name="Allowed Booking").one()
    assert booking.restaurant_id == demo
    assert emails == [booking.id]                     # confirmation scheduled as before


def test_missing_widget_config_fails_closed_for_bookings(client, monkeypatch, db, emails):
    demo = config.DEMO_CHAT_RESTAURANT_ID
    monkeypatch.setattr(chat_router, "_booking_enabled", lambda db_, restaurant: False)
    gemini = FakeGemini(monkeypatch, booking_args=_booking_args("No Config Booking"))
    assert _chat(client).status_code == 200
    assert llm_module.BOOKING_TOOL_NAME not in _declared(gemini.calls[0])
    db.expire_all()
    assert db.query(models.Booking).filter_by(restaurant_id=demo, customer_name="No Config Booking").count() == 0


def test_booking_enabled_helper_requires_an_explicit_config_row(db):
    restaurant = models.Restaurant(name="No Widget Row", address="", phone="", email="", seating_capacity=10)
    db.add(restaurant)
    db.commit()
    assert chat_router._booking_enabled(db, restaurant) is False


# --- Startup configuration ---

def _start(tmp_path, value):
    env = {k: v for k, v in os.environ.items() if k != "DEMO_CHAT_RESTAURANT_ID"}
    env.update({"GEMINI_API_KEY": "AIzaDEMOCHATTEST0000000000000000000",
                "ADMIN_API_KEY": "demo-chat-test-admin-key-000000",
                "DATABASE_URL": f"sqlite:///{tmp_path / 'demo.db'}", "LOG_DIR": str(tmp_path / "logs")})
    if value is not None:
        env["DEMO_CHAT_RESTAURANT_ID"] = value
    code = "from app import config; config.validate_config(); print('STARTED', config.DEMO_CHAT_RESTAURANT_ID)"
    return subprocess.run([sys.executable, "-c", textwrap.dedent(code)], cwd=BACKEND_DIR, env=env,
                          capture_output=True, text=True, timeout=120)


@pytest.mark.parametrize("value, expected", [(None, "STARTED None"), ("", "STARTED None"), ("7", "STARTED 7")])
def test_valid_demo_configuration_starts(tmp_path, value, expected):
    result = _start(tmp_path, value)
    assert result.returncode == 0 and expected in result.stdout, result.stdout + result.stderr


@pytest.mark.parametrize("value", ["0", "-3", "abc", "1,2", "1.5", "\u00b2", "\u0663", "1" * 30])
def test_invalid_demo_configuration_stops_the_server(tmp_path, value):
    result = _start(tmp_path, value)
    assert result.returncode == 1 and "DEMO_CHAT_RESTAURANT_ID" in result.stdout
