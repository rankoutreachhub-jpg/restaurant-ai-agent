"""
Receptionist Task 17 — staff experience across modules in real Chromium, on
the production-like two-host harness (tests/test_phase1_cross_host_browser.py:
unmodified admin.html on https://jantarai.com, real API on
https://api.jantarai.com; real sessions, CSRF, roles). Desktop, tablet and
phone. Nothing is sent: Gemini isn't called, email isn't configured.
"""

import secrets
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

import test_phase1_cross_host_browser as base
from app import inventory, models
from app.database import SessionLocal
from phase1_support import create_password_user, unique_email

tls_files = base.tls_files
two_host_servers = base.two_host_servers
browser = base.browser
context = base.context

PASSWORD = base.PASSWORD
SYSTEM = SimpleNamespace(auth_method="system", admin_user_id=None)
TABLET = {"width": 820, "height": 1180}
PHONE = {"width": 390, "height": 844}


def _user(rid, role=None, platform_role=None):
    db = SessionLocal()
    email = unique_email(role or platform_role)
    uid = create_password_user(db, email, PASSWORD, platform_role=platform_role,
                               restaurant_roles=[(rid, role)] if role else [])
    db.close()
    return {"email": email, "id": uid}


def _seed(rid):
    """A pie with a recipe (flour), one new order for 2 pies."""
    db = SessionLocal()
    try:
        pie = models.MenuItem(restaurant_id=rid, category="Mains", name="Pie", price=12)
        db.add(pie)
        db.commit()
        flour, _ = inventory.create_item(db, rid, {"name": "Flour", "category": "Dry", "unit": "kg",
                                                   "opening_quantity": "3", "min_threshold": "1"}, SYSTEM)
        inventory.set_recipe(db, rid, pie.id, [{"inventory_item_id": flour.id, "quantity": "500", "unit": "g"}])
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        order = models.Order(restaurant_id=rid, channel="widget", status="new", customer_name="Ola",
                             phone="07700900123", estimated_total=24, dedupe_key=secrets.token_hex(8),
                             created_at=now, updated_at=now)
        order.items.append(models.OrderItem(menu_item_id=pie.id, name="Pie", unit_price=12, quantity=2))
        order.events.append(models.OrderStatusEvent(from_status=None, to_status="new", actor_type="customer",
                                                    created_at=now))
        db.add(order)
        db.commit()
        return {"order": order.id, "flour": flour.id, "pie": pie.id}
    finally:
        db.close()


def _q(fn):
    db = SessionLocal()
    try:
        return fn(db)
    finally:
        db.close()


def _open(ctx, user, tab=None):
    page = ctx.new_page()
    base._sign_in(page, user)
    if tab:
        page.click(f'#tabs button[data-tab="{tab}"]')
    return page


def _new_context(browser, viewport):
    ctx = browser.new_context(ignore_https_errors=True, viewport=viewport, has_touch=viewport is not None)
    ctx.route("https://cdn.paddle.com/**", lambda route: route.abort())
    return ctx


# --- The dashboard shows exactly what the role may do ---------------------------------------

@pytest.mark.parametrize("role", ["kitchen_staff", "waiter", "accountant"])
def test_view_only_roles_get_locked_tabs_with_a_clear_notice(context, second_restaurant, role):
    user = _user(second_restaurant, role)
    page = _open(context, user, "menu")
    page.wait_for_selector("#readonly-menu")
    assert "can view the menu but can't change it" in page.inner_text("#readonly-menu")
    assert page.locator("#panel-menu button:not([disabled]), #panel-menu input:not([disabled])").count() == 0
    for tab in ("restaurant", "hours", "faqs", "bookings"):
        page.click(f'#tabs button[data-tab="{tab}"]')
        page.wait_for_selector(f"#readonly-{tab}")
        assert page.locator(f"#panel-{tab} form button:not([disabled])").count() == 0


def test_owner_and_front_desk_keep_their_controls(context, second_restaurant):
    owner = _user(second_restaurant, "owner")
    page = _open(context, owner, "menu")
    page.wait_for_selector("#menu-form button[type=submit]")
    assert page.locator("#menu-form button[type=submit]").is_enabled() and page.locator(".readonly-banner").count() == 0
    desk = _user(second_restaurant, "front_desk")
    page = _open(context, desk, "bookings")
    page.wait_for_selector("#booking-form button[type=submit]")
    assert page.locator("#booking-form button[type=submit]").is_enabled()            # bookings.manage
    page.click('#tabs button[data-tab="menu"]')
    page.wait_for_selector("#readonly-menu")                                          # but not restaurant.manage


def test_platform_support_is_read_only_but_can_copy_the_embed_code(context, second_restaurant):
    support = _user(None, platform_role="support_admin")
    page = context.new_page()
    base._sign_in(page, support)
    page.select_option("#restaurant-select", str(second_restaurant))
    page.click('#tabs button[data-tab="widget"]')
    page.wait_for_selector("#readonly-widget")
    copy = page.locator("#copy-embed-btn")
    if copy.count():
        assert copy.is_enabled()                                         # marked data-readonly-ok
    assert page.locator("#panel-widget form button:not([disabled])").count() == 0


# --- An owner's operations journey on a tablet ----------------------------------------------------

def test_owner_overview_to_kitchen_to_inventory_on_tablet(browser, second_restaurant):
    owner = _user(second_restaurant, "owner")
    seeded = _seed(second_restaurant)
    ctx = _new_context(browser, TABLET)
    try:
        page = _open(ctx, owner, "overview")
        page.wait_for_selector("#ov-awaiting strong")
        assert page.inner_text("#ov-awaiting strong") == "1"
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1")
        page.click("#ov-awaiting")                                       # card -> Orders board
        page.wait_for_selector('#tabs button[data-tab="orders"].active')
        page.get_by_role("button", name="Accept").first.click()
        page.wait_for_function("(id) => _ = [...document.querySelectorAll('*')].some(e => "
                               "e.textContent && e.textContent.includes('Order #' + id + ': Accepted'))",
                               arg=seeded["order"])
        assert _q(lambda d: d.get(models.Order, seeded["order"]).status) == "accepted"
        assert _q(lambda d: d.get(models.InventoryItem, seeded["flour"]).quantity_micro) == 2_000_000
        page.click('#tabs button[data-tab="overview"]')
        page.wait_for_function("() => document.querySelector('#ov-kitchen strong')?.textContent === '1'")
        page.click('#tabs button[data-tab="inventory"]')
        page.wait_for_selector(f'.inv-row[data-item-id="{seeded["flour"]}"]')
        assert "2 kg" in page.locator(f'.inv-row[data-item-id="{seeded["flour"]}"]').inner_text().replace("\n", " ")
    finally:
        ctx.close()


# --- Network interruption and refresh mid-operation --------------------------------------------------

def test_network_failure_shows_an_error_and_changes_nothing(context, second_restaurant):
    kitchen = _user(second_restaurant, "kitchen_staff")
    seeded = _seed(second_restaurant)
    page = _open(context, kitchen, "orders")
    page.get_by_role("button", name="Accept").first.wait_for()
    page.route("**/orders/*/status", lambda route: route.abort("internetdisconnected"))
    page.get_by_role("button", name="Accept").first.click()
    page.wait_for_selector("#panel-orders .error-banner")
    assert _q(lambda d: d.get(models.Order, seeded["order"]).status) == "new"
    assert "Accepted" not in page.inner_text("#panel-orders .error-banner")


def test_reload_during_an_operation_shows_the_true_state(context, second_restaurant):
    kitchen = _user(second_restaurant, "kitchen_staff")
    seeded = _seed(second_restaurant)
    page = _open(context, kitchen, "orders")
    page.get_by_role("button", name="Accept").first.wait_for()
    held = []
    page.route("**/orders/*/status", lambda route: held.append(route))
    page.get_by_role("button", name="Accept").first.click()
    page.wait_for_function("() => true")
    page.reload()                                                        # refresh while the request hangs
    for route in held:
        route.continue_()
    page.unroute("**/orders/*/status")
    page.wait_for_selector("#app-view", state="visible")                 # still signed in after refresh
    page.wait_for_timeout(300)                                           # the held request finishes (or not)
    status = _q(lambda d: d.get(models.Order, seeded["order"]).status)
    assert status in ("new", "accepted")
    page.click('#tabs button[data-tab="orders"]')
    card = page.locator(f'article.order-card[data-order-id="{seeded["order"]}"]')
    card.wait_for()
    # The board shows exactly what the database holds -- never a half-state.
    assert f"status-{status}" in card.get_attribute("class")
    assert _q(lambda d: d.query(models.OrderStatusEvent).filter_by(order_id=seeded["order"],
                                                                   to_status="accepted").count()) == \
        (1 if status == "accepted" else 0)


# --- Accessibility basics on every tab, desktop and phone ------------------------------------------------

_UNNAMED = """() => [...document.querySelectorAll('#app-view input, #app-view select, #app-view textarea, #app-view button')]
  .filter(el => el.offsetParent !== null && el.type !== 'hidden')
  .filter(el => {
    const named = el.getAttribute('aria-label') || el.getAttribute('title') || el.getAttribute('aria-labelledby')
      || (el.id && document.querySelector(`label[for="${el.id}"]`)) || el.closest('label')
      || (el.tagName === 'BUTTON' && el.textContent.trim());
    return !named;
  })
  .map(el => `${el.tagName.toLowerCase()}${el.id ? '#' + el.id : ''}${el.name ? '[name=' + el.name + ']' : ''}.${el.className}`)"""


@pytest.mark.parametrize("viewport", [None, PHONE], ids=["desktop", "phone"])
def test_every_control_has_an_accessible_name_and_nothing_overflows(browser, second_restaurant, viewport):
    owner = _user(second_restaurant, "owner")
    _seed(second_restaurant)
    ctx = _new_context(browser, viewport) if viewport else browser.new_context(ignore_https_errors=True)
    if not viewport:
        ctx.route("https://cdn.paddle.com/**", lambda route: route.abort())
    problems = {}
    try:
        page = _open(ctx, owner)
        for tab in ("overview", "restaurant", "menu", "hours", "faqs", "bookings", "orders", "support",
                    "inventory", "conversations", "widget", "subscription"):
            page.click(f'#tabs button[data-tab="{tab}"]')
            page.wait_for_timeout(400)
            unnamed = page.evaluate(_UNNAMED)
            if unnamed:
                problems[tab] = unnamed
            if viewport:
                assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1"), tab
        assert problems == {}
        assert page.locator("#tabs button").count() >= 12
        assert page.evaluate("[...document.querySelectorAll('#tabs button')].every(b => b.tabIndex >= 0)")
    finally:
        ctx.close()
