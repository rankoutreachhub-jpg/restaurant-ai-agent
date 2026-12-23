"""
Receptionist Task 17 — the customer's experience end to end in real
Chromium: the real embeddable widget (app/static_widget/widget.js) on a
separate "restaurant website" origin, talking to the real API over HTTP
(the harness of tests/test_widget_browser.py). Desktop, tablet and phone.
Gemini is scripted; email goes to an in-process recorder; nothing is sent.
"""

from datetime import date, timedelta
from types import SimpleNamespace

import pytest

import test_widget_browser as wb
from app import config, email_client, llm, models, orders
from app.database import SessionLocal

api_server = wb.api_server
host_page_server = wb.host_page_server
browser = wb.browser

VIEWPORTS = {"desktop": {"width": 1280, "height": 800}, "tablet": {"width": 820, "height": 1180},
             "phone": {"width": 390, "height": 844}}


@pytest.fixture()
def mail(monkeypatch):
    monkeypatch.setattr(config, "RESEND_API_KEY", "re_test_0000000000000000000000")
    monkeypatch.setattr(config, "EMAIL_FROM", "bookings@example.test")
    sent = []
    monkeypatch.setattr(email_client, "send_email", lambda **kw: sent.append(kw) or "msg")
    return sent


def _script(monkeypatch, steps):
    """steps: ("call", tool, args) / ("text", reply) / ("fail",) — one per Gemini request."""
    steps = list(steps)

    def fake(model, contents, config):
        kind, *rest = steps.pop(0)
        if kind == "fail":
            raise RuntimeError("Gemini unavailable")
        if kind == "call":
            return SimpleNamespace(text=None, function_calls=[SimpleNamespace(name=rest[0], args=rest[1])],
                                   candidates=[SimpleNamespace(content=SimpleNamespace(role="model", parts=[]))])
        return SimpleNamespace(text=rest[0], function_calls=[], candidates=[])

    monkeypatch.setattr(llm.client.models, "generate_content", fake)


def _site(client, admin_headers, rid, host_base, directory, api_base, name):
    key = wb._create_widget(client, admin_headers, rid, allowed_origins=[host_base], booking_enabled=True,
                            ordering_enabled=True)
    db = SessionLocal()
    if not db.query(models.MenuItem).filter_by(restaurant_id=rid, name="Pie").first():
        db.add(models.MenuItem(restaurant_id=rid, category="Mains", name="Pie", price=12))
        db.commit()
    db.close()
    wb._write_host_page(directory, name, wb._script_tag(api_base, key))
    return f"{host_base}/{name}"


def _ask(page, text, replies):
    page.fill(wb.INPUT, text)
    page.click(wb.SEND)
    wb._wait_for_reply_count(page, replies)
    return page.locator(wb.REPLY).nth(replies - 1).inner_text()


@pytest.mark.parametrize("device", list(VIEWPORTS))
def test_customer_books_and_orders_from_the_restaurant_website(device, client, admin_headers, second_restaurant,
                                                               api_server, host_page_server, browser,
                                                               monkeypatch, mail):
    host_base, directory = host_page_server
    url = _site(client, admin_headers, second_restaurant, host_base, directory, api_server, f"e2e-{device}.html")
    day = (date.today() + timedelta(days=21)).isoformat()
    _script(monkeypatch, [
        ("call", llm.BOOKING_TOOL_NAME, {"customer_name": f"Web {device}", "phone": "07700 900777",
                                         "email": f"web-{device}@example.com", "booking_date": day,
                                         "booking_time": "18:30", "party_size": 3}),
        ("text", "You're booked for 3 at 18:30."),
        ("call", orders.PLACE_ORDER_TOOL, {"customer_name": f"Web {device}", "phone": "07700 900777",
                                           "items": [{"item": "Pie", "quantity": 1}]}),
        ("text", "Your order has been received; the kitchen will confirm it."),
    ])
    ctx = browser.new_context(viewport=VIEWPORTS[device], has_touch=device != "desktop")
    try:
        page = ctx.new_page()
        page.goto(url)
        page.click(wb.LAUNCHER)
        page.wait_for_selector(wb.PANEL)
        assert "booked for 3 at 18:30" in _ask(page, f"Table for 3 on {day} at 6:30pm please", 2)
        assert "order has been received" in _ask(page, "And one pie to collect", 3)
        panel = page.locator(wb.PANEL).bounding_box()
        assert panel["x"] >= 0 and panel["x"] + panel["width"] <= VIEWPORTS[device]["width"] + 1
        assert page.locator(wb.INPUT).is_enabled() and page.locator(wb.SEND).is_visible()
    finally:
        ctx.close()
    db = SessionLocal()
    try:
        booking = db.query(models.Booking).filter_by(restaurant_id=second_restaurant,
                                                     customer_name=f"Web {device}").one()
        order = db.query(models.Order).filter_by(restaurant_id=second_restaurant,
                                                 customer_name=f"Web {device}").one()
        assert booking.status == "confirmed" and order.status == "new"
    finally:
        db.close()
    assert any(m["to_email"] == f"web-{device}@example.com" for m in mail)      # confirmation email


def test_a_booking_saved_before_the_ai_failed_is_shown_as_booked(client, admin_headers, second_restaurant,
                                                                 api_server, host_page_server, browser,
                                                                 monkeypatch, mail):
    host_base, directory = host_page_server
    url = _site(client, admin_headers, second_restaurant, host_base, directory, api_server, "e2e-recovery.html")
    day = (date.today() + timedelta(days=23)).isoformat()
    _script(monkeypatch, [
        ("call", llm.BOOKING_TOOL_NAME, {"customer_name": "Rae Recovery", "phone": "07700 900888",
                                         "email": "rae@example.com", "booking_date": day, "booking_time": "19:00",
                                         "party_size": 2}),
        ("fail",),
    ])
    ctx = browser.new_context(viewport=VIEWPORTS["phone"], has_touch=True)
    try:
        page = ctx.new_page()
        page.goto(url)
        page.click(wb.LAUNCHER)
        reply = _ask(page, f"Table for 2 on {day} at 7pm", 2)
        assert "Your table is booked: reference #" in reply and "something went wrong" not in reply.lower()
    finally:
        ctx.close()
    assert any(m["to_email"] == "rae@example.com" for m in mail)


def test_an_outage_shows_an_error_never_a_success(client, admin_headers, second_restaurant, api_server,
                                                  host_page_server, browser, monkeypatch, mail):
    host_base, directory = host_page_server
    url = _site(client, admin_headers, second_restaurant, host_base, directory, api_server, "e2e-outage.html")
    _script(monkeypatch, [("fail",)])
    page = browser.new_page()
    try:
        page.goto(url)
        page.click(wb.LAUNCHER)
        page.fill(wb.INPUT, "Book a table please")
        page.click(wb.SEND)
        page.wait_for_function(
            "document.querySelector('div[id$=\"-container\"]').shadowRoot.textContent.includes('went wrong')"
            " || document.querySelector('div[id$=\"-container\"]').shadowRoot.textContent.includes('try again')",
            timeout=5000)
        text = page.evaluate("document.querySelector('div[id$=\"-container\"]').shadowRoot.textContent")
        assert "booked" not in text.lower() and "confirmed" not in text.lower()
        assert page.locator(wb.INPUT).is_enabled()                            # the customer can try again
    finally:
        page.close()
    assert mail == []
