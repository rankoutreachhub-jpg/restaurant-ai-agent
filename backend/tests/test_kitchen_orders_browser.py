"""
Receptionist Task 12 — the kitchen order board (frontend/admin.html,
"Orders" tab) in real Chromium, on the production-like two-host harness of
tests/test_phase1_cross_host_browser.py: the unmodified page on
https://jantarai.com talking to the real API on https://api.jantarai.com
(loopback only), with real sessions, CSRF, roles and tenant scoping.
Orders are seeded directly in the test database.
"""

import itertools
from datetime import datetime
from pathlib import Path

import test_phase1_cross_host_browser as base
from app import models
from app.database import SessionLocal
from phase1_support import create_password_user, unique_email

tls_files = base.tls_files              # re-exported module fixtures
two_host_servers = base.two_host_servers
browser = base.browser
context = base.context

PASSWORD = base.PASSWORD
SCREENSHOT_DIR = Path("/tmp/claude-0/s/765481612860/scratchpad/screenshots")
_n = itertools.count(1)
XSS = '<img src=x onerror="window.__pwned=1"><b>bold</b>'


def _user(restaurant_id, role=None, platform_role=None):
    db = SessionLocal()
    email = unique_email(role or platform_role)
    create_password_user(db, email, PASSWORD, platform_role=platform_role,
                         restaurant_roles=[(restaurant_id, role)] if role else [])
    user_id = db.query(models.AdminUser.id).filter_by(email=email).scalar()
    db.close()
    return {"email": email, "id": user_id}


def _order(restaurant_id, status="new", name="Olive Order", items=(("Fish and Chips", 2, 12.5, "No vinegar"),),
           notes="Collecting at 7", channel="widget"):
    db = SessionLocal()
    order = models.Order(restaurant_id=restaurant_id, channel=channel, status=status, customer_name=name,
                         phone="07700 900888", notes=notes, dedupe_key=f"seed-{next(_n)}-{datetime.now().timestamp()}",
                         estimated_total=sum(q * p for _, q, p, _ in items))
    for item, qty, price, instr in items:
        order.items.append(models.OrderItem(name=item, quantity=qty, unit_price=price, instructions=instr))
    order.events.append(models.OrderStatusEvent(from_status=None, to_status="new", actor_type="customer"))
    db.add(order)
    db.commit()
    order_id = order.id
    db.close()
    return order_id


def _status_of(order_id):
    db = SessionLocal()
    try:
        return db.get(models.Order, order_id).status
    finally:
        db.close()


def _open(context, user, *, restaurant_id=None, viewport=None, clock=False):
    page = context.new_page()
    if viewport:
        page.set_viewport_size(viewport)
    if clock:
        page.clock.install()
    base._sign_in(page, user)
    if restaurant_id is not None:
        page.select_option("#restaurant-select", str(restaurant_id))
    page.click('#tabs button[data-tab="orders"]')
    page.wait_for_function("() => { const b = document.getElementById('orders-body');"
                           " return b && !b.hasAttribute('aria-busy'); }")
    return page


def _card(page, order_id):
    return page.locator(f'.order-card[data-order-id="{order_id}"]')


def _column_of(page, order_id):
    # The board re-renders on its auto-refresh; wait for the card rather than
    # querying in the instant between two renders (Task 19: race seen in a run).
    _card(page, order_id).wait_for(state="attached")
    return page.evaluate(
        "(id) => document.querySelector(`.order-card[data-order-id='${id}']`).closest('[data-column]').dataset.column",
        order_id)


def _screenshot(page, name):
    SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(SCREENSHOT_DIR / f"{name}.png"), full_page=True)


# --- The board -----------------------------------------------------------------------

def test_board_shows_orders_in_their_columns_with_full_details(context, second_restaurant):
    owner = _user(second_restaurant, "owner")
    new = _order(second_restaurant, items=(("Fish and Chips", 2, 12.5, "No vinegar"), ("Lemonade", 1, 2.75, None)))
    kitchen = _order(second_restaurant, status="preparing", name="Priya Prep")
    ready = _order(second_restaurant, status="ready", name="Rory Ready")
    done = _order(second_restaurant, status="completed", name="Dana Done")
    page = _open(context, owner)

    assert _column_of(page, new) == "new" and _column_of(page, kitchen) == "kitchen"
    assert _column_of(page, ready) == "ready" and _column_of(page, done) == "done"
    card = _card(page, new)
    text = card.inner_text()
    for expected in (f"Order #{new}", "Olive Order", "07700 900888", "2 × Fish and Chips", "No vinegar",
                     "1 × Lemonade", "Collecting at 7", "Website widget", "Est. £27.75", "Not paid online"):
        assert expected in text, expected
    assert card.locator(".order-status").inner_text() == "New"
    assert page.inner_text("#orders-count") == "1"
    _screenshot(page, "kitchen-board-desktop")


def test_staff_move_an_order_through_every_status(context, second_restaurant):
    kitchen = _user(second_restaurant, "kitchen_staff")
    order_id = _order(second_restaurant)
    page = _open(context, kitchen)
    for label, column, status in (("Accept", "kitchen", "accepted"), ("Start preparing", "kitchen", "preparing"),
                                  ("Mark ready", "ready", "ready"), ("Complete", "done", "completed")):
        _card(page, order_id).get_by_role("button", name=label).click()
        page.wait_for_function(
            "([id, s]) => { const c = document.querySelector(`.order-card[data-order-id='${id}']`);"
            " return c && c.classList.contains('status-' + s); }", arg=[order_id, status])
        assert _column_of(page, order_id) == column
        assert _status_of(order_id) == status
        assert f"Order #{order_id}" in page.inner_text("#orders-notice")
    assert _card(page, order_id).locator("button").count() == 0          # final: no more actions


def test_cancel_asks_for_confirmation(context, second_restaurant):
    manager = _user(second_restaurant, "manager")
    order_id = _order(second_restaurant)
    page = _open(context, manager)
    page.once("dialog", lambda dialog: dialog.dismiss())
    _card(page, order_id).get_by_role("button", name="Cancel order").click()
    page.wait_for_timeout(300)
    assert _status_of(order_id) == "new"                                  # dismissed: nothing changed
    page.once("dialog", lambda dialog: dialog.accept())
    _card(page, order_id).get_by_role("button", name="Cancel order").click()
    page.wait_for_function(f"() => document.querySelector(\".order-card[data-order-id='{order_id}']\")"
                           ".classList.contains('status-cancelled')")
    assert _status_of(order_id) == "cancelled" and _column_of(page, order_id) == "done"


def test_a_stale_board_gets_a_clear_conflict_and_the_real_status(context, second_restaurant):
    owner = _user(second_restaurant, "owner")
    order_id = _order(second_restaurant)
    page = _open(context, owner)
    db = SessionLocal()
    order = db.get(models.Order, order_id)
    order.status = "accepted"                                             # someone else, meanwhile
    db.commit()
    db.close()
    _card(page, order_id).get_by_role("button", name="Accept").click()
    page.wait_for_selector("#orders-notice .error-banner")
    assert "someone else updated it" in page.inner_text("#orders-notice")
    page.wait_for_function(f"() => document.querySelector(\".order-card[data-order-id='{order_id}']\")"
                           ".classList.contains('status-accepted')")


def test_new_orders_appear_automatically(context, second_restaurant):
    owner = _user(second_restaurant, "owner")
    page = _open(context, owner, clock=True)
    assert page.locator("#orders-empty").is_visible()
    order_id = _order(second_restaurant, name="Late Arrival")
    page.clock.fast_forward(21000)                                        # one refresh interval
    page.wait_for_selector(f'.order-card[data-order-id="{order_id}"]')
    assert page.inner_text("#orders-count") == "1"


# --- Permissions ---------------------------------------------------------------------

def test_platform_support_can_see_but_not_change(context, second_restaurant):
    support = _user(None, platform_role="support_admin")
    order_id = _order(second_restaurant)
    page = _open(context, support, restaurant_id=second_restaurant)
    assert _card(page, order_id).is_visible()
    assert _card(page, order_id).locator("button").count() == 0
    assert page.locator("#orders-readonly").is_visible()
    status = page.evaluate(
        "async ([r, o]) => (await api(`/admin/restaurant/${r}/orders/${o}/status`, {method: 'POST',"
        " body: JSON.stringify({to_status: 'accepted', expected_status: 'new'})})).status",
        [second_restaurant, order_id])
    assert status == 403 and _status_of(order_id) == "new"


def test_accountants_cannot_see_orders(context, second_restaurant):
    accountant = _user(second_restaurant, "accountant")
    _order(second_restaurant, name="Hidden From Accounts")
    page = _open(context, accountant)
    assert "can't view orders" in page.inner_text("#orders-body")
    assert "Hidden From Accounts" not in page.content()
    assert page.locator("#orders-count").is_hidden()


def test_another_restaurants_orders_never_appear(context, second_restaurant, client, admin_headers):
    owner = _user(second_restaurant, "owner")
    other = client.post("/admin/platform/restaurants", headers=admin_headers, json={
        "name": "Board Neighbour", "address": "1 N St", "phone": "0100", "email": "n@example.com",
    }).json()["restaurant"]["id"]
    theirs = _order(other, name="Neighbour Customer")
    page = _open(context, owner)
    assert page.locator(f'#restaurant-select option[value="{other}"]').count() == 0
    page.evaluate("async (rid) => { currentRestaurantId = rid; await loadOrdersTab(); }", other)
    assert "Neighbour Customer" not in page.inner_text("body")
    statuses = page.evaluate(
        """async ([own, other, id]) => [
            (await api(`/admin/restaurant/${other}/orders`)).status,
            (await api(`/admin/restaurant/${other}/orders/${id}`)).status,
            (await api(`/admin/restaurant/${own}/orders/${id}`)).status,
            (await api(`/admin/restaurant/${own}/orders/${id}/status`, {method: 'POST',
                body: JSON.stringify({to_status: 'accepted', expected_status: 'new'})})).status,
        ]""", [second_restaurant, other, theirs])
    assert statuses == [404, 404, 404, 404] and _status_of(theirs) == "new"


def test_expired_session_signs_out_without_changing_anything(context, second_restaurant):
    owner = _user(second_restaurant, "owner")
    order_id = _order(second_restaurant)
    page = _open(context, owner)
    db = SessionLocal()
    for row in db.query(models.AdminSession).filter_by(admin_user_id=owner["id"]).all():
        row.revoked_at = datetime.utcnow()
    db.commit()
    db.close()
    _card(page, order_id).get_by_role("button", name="Accept").click()
    page.wait_for_selector("#login-view", state="visible")
    assert "Your session has ended" in page.inner_text("#login-error")
    assert _status_of(order_id) == "new" and "Olive Order" not in page.inner_text("body")


# --- Safety and layout ---------------------------------------------------------------

def test_customer_text_is_shown_as_text_never_html(context, second_restaurant):
    owner = _user(second_restaurant, "owner")
    order_id = _order(second_restaurant, name=XSS, notes=XSS, items=((XSS, 1, 1.0, XSS),))
    page = _open(context, owner)
    card = _card(page, order_id)
    assert card.inner_text().count(XSS) == 4
    assert card.locator("img, b").count() == 0
    page.wait_for_timeout(200)
    assert page.evaluate("window.__pwned") is None


def test_kitchen_tablet_and_phone_layout(browser, second_restaurant):
    owner = _user(second_restaurant, "owner")
    _order(second_restaurant)
    _order(second_restaurant, status="preparing", name="Priya Prep")
    ctx = browser.new_context(ignore_https_errors=True, viewport={"width": 390, "height": 844},
                              device_scale_factor=2, is_mobile=True, has_touch=True)
    ctx.route("https://cdn.paddle.com/**", lambda route: route.abort())
    try:
        page = _open(ctx, owner)
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1")
        columns = page.locator(".order-column")
        first, second = columns.nth(0).bounding_box(), columns.nth(1).bounding_box()
        assert second["y"] > first["y"]                                     # stacked on a phone
        button = page.locator(".order-actions button").first.bounding_box()
        assert button["height"] >= 40
        _screenshot(page, "kitchen-board-mobile")
    finally:
        ctx.close()


def test_ordering_switch_is_in_widget_settings(context, second_restaurant):
    owner = _user(second_restaurant, "owner")
    page = context.new_page()
    base._sign_in(page, owner)
    page.click('#tabs button[data-tab="widget"]')
    page.wait_for_selector("input[name='ordering_enabled']")
    assert not page.is_checked("input[name='ordering_enabled']")            # off by default
    page.check("input[name='ordering_enabled']")
    page.click("#widget-settings-form button[type='submit']")
    page.wait_for_function("() => document.getElementById('widget-save-feedback').textContent.length > 0")
    db = SessionLocal()
    try:
        assert db.query(models.WidgetConfig.ordering_enabled).filter_by(restaurant_id=second_restaurant).scalar()
    finally:
        db.close()
