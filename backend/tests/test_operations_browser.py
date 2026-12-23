"""
Receptionist Task 15 — the Overview tab (frontend/admin.html) in real
Chromium, on the production-like two-host harness of
tests/test_phase1_cross_host_browser.py (real sessions, CSRF, roles and
tenant scoping). Records are seeded in the test database relative to the
real clock; Gemini is a fake; nothing is sent.
"""

import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

import test_phase1_cross_host_browser as base
from app import inventory, llm, models, restaurant_time
from app.database import SessionLocal
from phase1_support import create_password_user, unique_email

tls_files = base.tls_files
two_host_servers = base.two_host_servers
browser = base.browser
context = base.context

PASSWORD = base.PASSWORD
SCREENSHOT_DIR = Path("/tmp/claude-0/s/765481612860/scratchpad/screenshots")
XSS = '<img src=x onerror="window.__pwned=1"><b>bold</b>'
SYSTEM = SimpleNamespace(auth_method="system", admin_user_id=None)


def _now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _user(rid, role=None, platform_role=None):
    db = SessionLocal()
    email = unique_email(role or platform_role)
    user_id = create_password_user(db, email, PASSWORD, platform_role=platform_role,
                                   restaurant_roles=[(rid, role)] if role else [])
    db.close()
    return {"email": email, "id": user_id}


def _seed(rid, *, item_name="Cream"):
    """Today: 2 confirmed bookings (7 covers) + 1 cancelled; tomorrow 1 booking; orders 1 new (25 min),
    1 preparing, 1 ready; an urgent unassigned case; one out-of-stock item; one open handoff."""
    db = SessionLocal()
    try:
        today = restaurant_time.today()
        for day, party, status in ((today, 3, "confirmed"), (today, 4, "confirmed"), (today, 2, "cancelled"),
                                   (today + timedelta(days=1), 6, "confirmed")):
            db.add(models.Booking(restaurant_id=rid, customer_name="Ann", phone="0770", email="a@example.com",
                                  booking_date=day, booking_time=datetime(2026, 1, 1, 19).time(), party_size=party,
                                  status=status, created_at=_now() - timedelta(minutes=40)))
        for status, minutes in (("new", 25), ("preparing", 15), ("ready", 5)):
            created = _now() - timedelta(minutes=minutes)
            o = models.Order(restaurant_id=rid, channel="web", status=status, customer_name="Bo", phone="07700900002",
                             estimated_total=10, dedupe_key=secrets.token_hex(8), created_at=created,
                             updated_at=created)
            o.items.append(models.OrderItem(name="Pie", unit_price=10, quantity=1))
            o.events.append(models.OrderStatusEvent(from_status=None, to_status="new", actor_type="customer",
                                                    created_at=created))
            db.add(o)
        case = models.SupportCase(restaurant_id=rid, channel="widget", subject="s", category="complaint",
                                  priority="urgent", status="new", created_at=_now() - timedelta(minutes=30),
                                  updated_at=_now() - timedelta(minutes=30))
        db.add(case)
        db.flush()
        db.add(models.SupportCaseEvent(case_id=case.id, event_type="status", to_value="new", actor_type="customer",
                                       created_at=case.created_at))
        db.add(models.Conversation(restaurant_id=rid, public_token=secrets.token_urlsafe(24), channel="widget",
                                   needs_attention=True, handoff_count=1,
                                   handoff_requested_at=_now() - timedelta(minutes=12)))
        db.commit()
        inventory.create_item(db, rid, {"name": item_name, "category": "Dairy", "unit": "litre",
                                        "min_threshold": "1"}, SYSTEM)
    finally:
        db.close()


def _open(context, user, *, restaurant_id=None):
    page = context.new_page()
    base._sign_in(page, user)
    if restaurant_id is not None:
        page.select_option("#restaurant-select", str(restaurant_id))
    page.click('#tabs button[data-tab="overview"]')
    _wait(page)
    return page


def _wait(page):
    page.wait_for_function("() => { const b = document.getElementById('ov-body');"
                           " return b && !b.hasAttribute('aria-busy'); }")


def _card(page, card_id):
    return page.locator(f"#{card_id} strong").inner_text()


def _shot(page, name):
    SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(SCREENSHOT_DIR / f"{name}.png"), full_page=True)


def test_overview_shows_the_recorded_figures(context, second_restaurant):
    owner = _user(second_restaurant, "owner")
    _seed(second_restaurant)
    page = _open(context, owner)
    figures = {c: _card(page, c) for c in ("ov-bookings", "ov-orders", "ov-awaiting", "ov-kitchen", "ov-ready",
                                           "ov-support", "ov-priority", "ov-stock", "ov-handoffs")}
    assert figures == {"ov-bookings": "2", "ov-orders": "3", "ov-awaiting": "1", "ov-kitchen": "1", "ov-ready": "1",
                       "ov-support": "1", "ov-priority": "1 / 0", "ov-stock": "0 / 1", "ov-handoffs": "1"}
    assert "7 covers" in page.inner_text("#ov-bookings")
    attention = page.inner_text("#ov-attention")
    assert "waited" in attention and "Urgent support case" in attention and "Cream is recorded as out of stock" in attention
    assert "waiting for a member of staff" in attention
    assert "New support case (urgent priority)" in page.inner_text("#ov-activity")
    assert "no online payment" in page.inner_text("#ov-not-available")
    assert "£" not in page.inner_text("#ov-body")
    _shot(page, "overview-desktop")


def test_date_filters_and_links_to_modules(context, second_restaurant):
    owner = _user(second_restaurant, "owner")
    _seed(second_restaurant)
    page = _open(context, owner)
    page.get_by_role("button", name="Tomorrow").click()
    _wait(page)
    page.wait_for_function("() => document.querySelector('#ov-bookings strong').textContent === '1'")
    assert _card(page, "ov-orders") == "0" and _card(page, "ov-awaiting") == "1"     # live figures stay live
    assert "No recorded activity on this day" in page.inner_text("#ov-activity-empty")
    page.get_by_role("button", name="Today").click()
    _wait(page)
    page.wait_for_function("() => document.querySelector('#ov-bookings strong').textContent === '2'")
    page.click("#ov-awaiting")
    page.wait_for_selector('#tabs button[data-tab="orders"].active')
    assert page.locator("#panel-orders").is_visible()


def test_empty_and_error_states(context, second_restaurant):
    owner = _user(second_restaurant, "owner")
    page = _open(context, owner)
    assert _card(page, "ov-bookings") == "0" and _card(page, "ov-orders") == "0"
    assert "Nothing needs attention" in page.inner_text("#ov-attention-empty")
    page.route("**/operations/overview*", lambda route: route.fulfill(
        status=500, content_type="application/json", body='{"detail": "Overview hiccup."}'))
    page.click("#ov-refresh")
    page.wait_for_selector("#ov-body .error-banner")
    assert "Overview hiccup." in page.inner_text("#ov-body")


@pytest.mark.parametrize("role", ["kitchen_staff", "front_desk", "waiter", "accountant"])
def test_other_roles_are_pointed_to_their_own_tabs(context, second_restaurant, role):
    user = _user(second_restaurant, role)
    _seed(second_restaurant)
    page = _open(context, user)
    assert "for owners and managers" in page.inner_text("#ov-no-access")
    assert page.locator(".ov-card").count() == 0


def test_platform_support_sees_a_read_only_overview(context, second_restaurant):
    support_admin = _user(None, platform_role="support_admin")
    _seed(second_restaurant)
    page = _open(context, support_admin, restaurant_id=second_restaurant)
    page.wait_for_function("() => document.querySelector('#ov-orders strong')?.textContent === '3'")


def test_assistant_reply_is_text_and_read_only(context, second_restaurant, monkeypatch):
    owner = _user(second_restaurant, "owner")
    _seed(second_restaurant)
    steps = [("call", "attention_items", {}), ("text", XSS + "\nConfirmed facts: 1 order is waiting.")]

    def fake(model, contents, config):
        kind, *rest = steps.pop(0)
        if kind == "call":
            return SimpleNamespace(text=None, function_calls=[SimpleNamespace(name=rest[0], args=rest[1])],
                                   candidates=[SimpleNamespace(content=SimpleNamespace(role="model", parts=[]))])
        return SimpleNamespace(text=rest[0], function_calls=[], candidates=[])

    monkeypatch.setattr(llm.client.models, "generate_content", fake)
    page = _open(context, owner)
    page.fill("#ov-ask-text", "What needs my attention?")
    page.click("#ov-ask")
    page.wait_for_selector("#ov-reply")
    assert XSS in page.inner_text("#ov-reply") and "Confirmed facts" in page.inner_text("#ov-reply")
    assert page.locator("#ov-answer img, #ov-answer b").count() == 0 and page.evaluate("window.__pwned") is None
    assert page.locator("#ov-answer button").count() == 0                 # no action buttons, nothing to confirm


def test_dynamic_text_is_escaped(context, second_restaurant):
    owner = _user(second_restaurant, "owner")
    _seed(second_restaurant, item_name=XSS)
    page = _open(context, owner)
    assert XSS in page.inner_text("#ov-attention")
    assert page.inner_text("#ov-body").count(XSS) >= 2                    # attention + stock alerts
    assert page.locator("#panel-overview img, #panel-overview b").count() == 0
    page.wait_for_timeout(200)
    assert page.evaluate("window.__pwned") is None


def test_another_restaurant_never_appears(context, second_restaurant, client, admin_headers):
    owner = _user(second_restaurant, "owner")
    other = client.post("/admin/platform/restaurants", headers=admin_headers, json={
        "name": "Ops Neighbour", "address": "1 S St", "phone": "0100", "email": "s@example.com",
    }).json()["restaurant"]["id"]
    _seed(other, item_name="Neighbour saffron")
    page = _open(context, owner)
    assert "Neighbour saffron" not in page.inner_text("body") and _card(page, "ov-orders") == "0"
    status = page.evaluate("async (rid) => (await api(`/admin/restaurant/${rid}/operations/overview`)).status", other)
    assert status == 404


def test_expired_session_signs_out(context, second_restaurant):
    owner = _user(second_restaurant, "owner")
    _seed(second_restaurant)
    page = _open(context, owner)
    db = SessionLocal()
    for row in db.query(models.AdminSession).filter_by(admin_user_id=owner["id"]).all():
        row.revoked_at = _now()
    db.commit()
    db.close()
    page.click("#ov-refresh")
    page.wait_for_selector("#login-view", state="visible")
    assert "Your session has ended" in page.inner_text("#login-error")
    assert "Cream" not in page.inner_text("body")


def test_phone_layout(browser, second_restaurant):
    owner = _user(second_restaurant, "owner")
    _seed(second_restaurant)
    ctx = browser.new_context(ignore_https_errors=True, viewport={"width": 390, "height": 844},
                              device_scale_factor=2, is_mobile=True, has_touch=True)
    ctx.route("https://cdn.paddle.com/**", lambda route: route.abort())
    try:
        page = _open(ctx, owner)
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1")
        assert page.locator("#ov-awaiting").bounding_box()["height"] >= 44
        _shot(page, "overview-mobile")
    finally:
        ctx.close()
