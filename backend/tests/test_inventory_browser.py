"""
Receptionist Task 14 — the Inventory tab (frontend/admin.html) in real
Chromium, on the production-like two-host harness of
tests/test_phase1_cross_host_browser.py (unmodified page on
https://jantarai.com, real API on https://api.jantarai.com, loopback only;
real sessions, CSRF, roles and tenant scoping). Gemini is a fake and email
sending is replaced by an in-process recorder: nothing real is sent.
"""

from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

import test_phase1_cross_host_browser as base
from app import config, email_client, inventory, llm, models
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


@pytest.fixture()
def mail(monkeypatch):
    monkeypatch.setattr(config, "RESEND_API_KEY", "re_test_0000000000000000000000")
    monkeypatch.setattr(config, "EMAIL_FROM", "stock@example.test")
    sent = []
    monkeypatch.setattr(email_client, "send_email", lambda **kw: sent.append(kw) or "msg")
    return sent


def _user(restaurant_id, role=None, platform_role=None):
    db = SessionLocal()
    email = unique_email(role or platform_role)
    user_id = create_password_user(db, email, PASSWORD, platform_role=platform_role,
                                   restaurant_roles=[(restaurant_id, role)] if role else [])
    db.close()
    return {"email": email, "id": user_id}


def _item(rid, name="Plain flour", unit="kg", quantity="5", minimum="2", **extra):
    db = SessionLocal()
    try:
        item, _ = inventory.create_item(db, rid, {"name": name, "category": extra.pop("category", "Dry goods"),
                                                  "unit": unit, "opening_quantity": quantity,
                                                  "min_threshold": minimum, **extra}, SYSTEM)
        return item.id
    finally:
        db.close()


def _db_item(item_id):
    db = SessionLocal()
    try:
        item = db.get(models.InventoryItem, item_id)
        return {"quantity": inventory.fmt(item.quantity_micro), "name": item.name, "version": item.version}
    finally:
        db.close()


def _menu_item(rid, name="Pie"):
    db = SessionLocal()
    item = models.MenuItem(restaurant_id=rid, category="Mains", name=name, price=9.0)
    db.add(item)
    db.commit()
    item_id = item.id
    db.close()
    return item_id


def _open(context, user, *, restaurant_id=None):
    page = context.new_page()
    base._sign_in(page, user)
    if restaurant_id is not None:
        page.select_option("#restaurant-select", str(restaurant_id))
    page.click('#tabs button[data-tab="inventory"]')
    page.wait_for_function("() => { const b = document.getElementById('inventory-body');"
                           " return b && !b.hasAttribute('aria-busy'); }")
    return page


def _wait_items(page):
    page.wait_for_function("() => { const l = document.getElementById('inv-items');"
                           " return l && !l.hasAttribute('aria-busy'); }")


def _row(page, item_id):
    return page.locator(f'.inv-row[data-item-id="{item_id}"]')


def _shot(page, name):
    SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(SCREENSHOT_DIR / f"{name}.png"), full_page=True)


# --- Stock overview, items, movements --------------------------------------------------

def test_overview_add_item_and_record_a_delivery(context, second_restaurant, mail):
    owner = _user(second_restaurant, "owner")
    low = _item(second_restaurant, "Butter", quantity="1", minimum="2", supplier_name="Dairy Co")
    _item(second_restaurant, "Cream", quantity="0", minimum="1", unit="litre")
    _item(second_restaurant, "Salt", quantity="9", minimum="1")
    page = _open(context, owner)
    _wait_items(page)
    assert (page.inner_text("#inv-active"), page.inner_text("#inv-low"), page.inner_text("#inv-out")) == ("3", "1", "1")
    assert page.inner_text("#inventory-count") == "2"
    assert "Low" in _row(page, low).inner_text() and "Dairy Co" in _row(page, low).inner_text()

    page.click("#inv-add")
    page.fill("#inv-f-name", "Basmati rice")
    page.fill("#inv-f-category", "Dry goods")
    page.select_option("#inv-f-unit", "kg")
    page.fill("#inv-f-opening", "10")
    page.fill("#inv-f-min", "3")
    page.fill("#inv-f-cost", "1.20")
    page.click("#inv-f-save")
    page.wait_for_selector("#inventory-notice .notice-banner")
    assert "Basmati rice added" in page.inner_text("#inventory-notice")
    _wait_items(page)
    rice = page.locator(".inv-row", has_text="Basmati rice")
    rice_id = int(rice.get_attribute("data-item-id"))
    assert "10" in rice.inner_text() and "£1.2" in rice.inner_text()

    rice.get_by_role("button", name="Record stock").click()
    page.select_option("#inv-s-type", "received")
    page.fill("#inv-s-qty", "2500")
    page.select_option("#inv-s-unit", "g")
    page.fill("#inv-s-ref", "INV-55")
    page.click("#inv-s-save")
    page.wait_for_function("() => document.getElementById('inventory-notice').textContent.includes('Now 12.5 kg')")
    assert _db_item(rice_id)["quantity"] == "12.5"
    _shot(page, "inventory-stock-desktop")


def test_refused_movements_show_the_reason_and_change_nothing(context, second_restaurant):
    owner = _user(second_restaurant, "owner")
    item_id = _item(second_restaurant, "Eggs", unit="piece", quantity="6", minimum="0")
    page = _open(context, owner)
    _wait_items(page)
    _row(page, item_id).get_by_role("button", name="Record stock").click()
    page.select_option("#inv-s-type", "wastage")
    page.fill("#inv-s-qty", "10")
    page.fill("#inv-s-reason", "Dropped tray")
    page.click("#inv-s-save")
    page.wait_for_selector("#inventory-notice .error-banner")
    assert "below zero" in page.inner_text("#inventory-notice")
    page.select_option("#inv-s-type", "correction")
    page.fill("#inv-s-qty", "4")
    page.fill("#inv-s-reason", "Morning count")
    page.click("#inv-s-save")
    page.wait_for_function("() => document.getElementById('inventory-notice').textContent.includes('Now 4 pieces')")
    assert _db_item(item_id)["quantity"] == "4"


def test_filters_search_and_empty_state(context, second_restaurant):
    owner = _user(second_restaurant, "owner")
    _item(second_restaurant, "Butter", quantity="1", minimum="2", category="Dairy")
    _item(second_restaurant, "Salt", quantity="9", minimum="1")
    page = _open(context, owner)
    _wait_items(page)
    assert page.locator(".inv-row").count() == 2
    page.click(".inv-card.low")
    _wait_items(page)
    page.wait_for_function("() => document.querySelectorAll('.inv-row').length === 1")
    assert "Butter" in page.inner_text("#inv-items")
    page.select_option("#inv-level", "")
    page.select_option("#inv-category", "Dairy")
    page.wait_for_function("() => document.querySelectorAll('.inv-row').length === 1")
    page.select_option("#inv-category", "")
    page.fill("#inv-search", "no-such-thing")
    page.wait_for_selector("#inv-empty")
    assert "No inventory items match" in page.inner_text("#inv-empty")


def test_empty_inventory_and_loading_error(context, second_restaurant):
    owner = _user(second_restaurant, "owner")
    page = _open(context, owner)
    _wait_items(page)
    assert "No inventory items yet" in page.inner_text("#inv-empty")
    assert page.locator("#inventory-count").is_hidden()
    page.route("**/inventory/items?*", lambda route: route.fulfill(
        status=500, content_type="application/json", body='{"detail": "Stock service hiccup."}'))
    page.fill("#inv-search", "x")
    page.wait_for_selector("#inv-items .error-banner")
    assert "Stock service hiccup." in page.inner_text("#inv-items")


def test_history_and_reversal(context, second_restaurant):
    owner = _user(second_restaurant, "owner")
    item_id = _item(second_restaurant, "Tomatoes", quantity="5")
    page = _open(context, owner)
    _wait_items(page)
    _row(page, item_id).get_by_role("button", name="History").click()
    page.wait_for_selector("#inv-history .inv-row")
    [opening] = page.locator("#inv-history .inv-row").all()
    assert "Stock count" in opening.inner_text() and "+5" in opening.inner_text()
    page.once("dialog", lambda dialog: dialog.accept("Entered by mistake"))
    opening.get_by_role("button", name="Reverse").click()
    page.wait_for_function("() => document.getElementById('inventory-notice').textContent.includes('Reversed')")
    page.wait_for_function("() => document.querySelectorAll('#inv-history .inv-row').length === 2")
    assert "Entered by mistake" in page.inner_text("#inv-history")
    assert _db_item(item_id)["quantity"] == "0"
    assert page.locator("#inv-history [data-reverse]").count() == 0     # neither can be reversed now


# --- Menu, recipes, availability ----------------------------------------------------------

def test_recipe_and_availability(context, second_restaurant):
    owner = _user(second_restaurant, "owner")
    flour = _item(second_restaurant, "Pie flour", quantity="1", minimum="0")
    pie = _menu_item(second_restaurant, "Pie")
    page = _open(context, owner)
    page.click('[data-view="menu"]')
    row = page.locator(f'.inv-row[data-menu-id="{pie}"]')
    row.wait_for()
    assert "No recipe — stock use unknown" in row.inner_text() and "Available" in row.inner_text()
    row.get_by_role("button", name="Add recipe").click()
    page.click("#inv-r-add")
    page.select_option(".r-item", str(flour))
    page.fill(".r-qty", "250")
    page.select_option(".r-unit", "g")
    page.click("#inv-r-save")
    page.wait_for_function("() => document.getElementById('inventory-notice').textContent.includes('Recipe for Pie saved')")
    row = page.locator(f'.inv-row[data-menu-id="{pie}"]')
    page.wait_for_function("(id) => (document.querySelector(`.inv-row[data-menu-id='${id}']`) || {}).textContent"
                           "?.includes('Stock covers 4 portions')", arg=pie)
    row.get_by_role("button", name="Mark sold out").click()
    page.wait_for_function("(id) => (document.querySelector(`.inv-row[data-menu-id='${id}'] .inv-avail`) || {})"
                           ".textContent === 'Sold out'", arg=pie)
    db = SessionLocal()
    assert db.get(models.MenuItem, pie).availability == "sold_out"
    assert db.query(models.RecipeIngredient).filter_by(menu_item_id=pie).one().quantity_micro == 250_000
    db.close()


# --- AI assistant ---------------------------------------------------------------------------

def test_assistant_answer_and_confirmed_proposal(context, second_restaurant, monkeypatch):
    owner = _user(second_restaurant, "owner")
    item_id = _item(second_restaurant, "Lemons", unit="piece", quantity="10", minimum="5")
    steps = [("call", "propose_stock_movement", {"item_name": "Lemons", "movement_type": "received",
                                                 "quantity": "24", "unit": "pieces", "reason": "Delivery"}),
             ("text", XSS + " I've prepared it — press Confirm to record it.")]

    def fake(model, contents, config):
        kind, *rest = steps.pop(0)
        if kind == "call":
            return SimpleNamespace(text=None, function_calls=[SimpleNamespace(name=rest[0], args=rest[1])],
                                   candidates=[SimpleNamespace(content=SimpleNamespace(role="model", parts=[]))])
        return SimpleNamespace(text=rest[0], function_calls=[], candidates=[])

    monkeypatch.setattr(llm.client.models, "generate_content", fake)
    page = _open(context, owner)
    page.click('[data-view="assistant"]')
    page.fill("#inv-ask-text", "We got 24 lemons")
    page.click("#inv-ask")
    page.wait_for_selector("#inv-reply")
    assert XSS in page.inner_text("#inv-reply") and page.locator("#inv-answer img, #inv-answer b").count() == 0
    assert "Proposed — not recorded yet" in page.inner_text(".inv-proposal")
    assert _db_item(item_id)["quantity"] == "10"                         # nothing applied yet
    page.click("[data-confirm='0']")
    page.wait_for_function("() => document.querySelector('.inv-proposal').textContent.includes('Recorded:')")
    assert _db_item(item_id)["quantity"] == "34"
    assert page.evaluate("window.__pwned") is None
    _shot(page, "inventory-assistant-desktop")


# --- Permissions, tenancy, session, safety ----------------------------------------------------

def test_accountant_reads_but_cannot_change(context, second_restaurant):
    accountant = _user(second_restaurant, "accountant")
    item_id = _item(second_restaurant, "Butter")
    page = _open(context, accountant)
    _wait_items(page)
    assert _row(page, item_id).count() == 1
    assert page.locator("#inv-add, [data-act='stock'], [data-act='edit']").count() == 0
    page.click('[data-view="menu"]')
    page.wait_for_function("() => { const m = document.getElementById('inv-menu'); return m && !m.hasAttribute('aria-busy'); }")
    assert page.locator("[data-avail], [data-recipe]").count() == 0
    status = page.evaluate(
        "async ([r, i]) => (await api(`/admin/restaurant/${r}/inventory/items/${i}/movements`, {method: 'POST',"
        " body: JSON.stringify({movement_type: 'received', quantity: '1'})})).status", [second_restaurant, item_id])
    assert status == 403 and _db_item(item_id)["quantity"] == "5"


def test_kitchen_staff_record_stock_but_cannot_edit_items(context, second_restaurant):
    kitchen = _user(second_restaurant, "kitchen_staff")
    item_id = _item(second_restaurant, "Butter")
    page = _open(context, kitchen)
    _wait_items(page)
    assert _row(page, item_id).locator("[data-act='stock']").count() == 1
    assert page.locator("#inv-add, [data-act='edit']").count() == 0


@pytest.mark.parametrize("role", ["waiter", "front_desk"])
def test_roles_without_inventory_access_see_nothing(context, second_restaurant, role):
    user = _user(second_restaurant, role)
    _item(second_restaurant, "Secret saffron")
    page = _open(context, user)
    assert "can't view inventory" in page.inner_text("#inventory-body")
    assert "Secret saffron" not in page.content() and page.locator("#inventory-count").is_hidden()


def test_platform_support_is_read_only(context, second_restaurant):
    support_admin = _user(None, platform_role="support_admin")
    item_id = _item(second_restaurant, "Butter")
    page = _open(context, support_admin, restaurant_id=second_restaurant)
    _wait_items(page)
    assert _row(page, item_id).count() == 1 and page.locator("[data-act='stock'], #inv-add").count() == 0


def test_another_restaurants_inventory_never_appears(context, second_restaurant, client, admin_headers):
    owner = _user(second_restaurant, "owner")
    other = client.post("/admin/platform/restaurants", headers=admin_headers, json={
        "name": "Stock Neighbour", "address": "1 S St", "phone": "0100", "email": "s@example.com",
    }).json()["restaurant"]["id"]
    theirs = _item(other, "Neighbour truffles")
    page = _open(context, owner)
    _wait_items(page)
    assert "Neighbour truffles" not in page.inner_text("body")
    statuses = page.evaluate(
        """async ([own, other, id]) => [
            (await api(`/admin/restaurant/${other}/inventory/items`)).status,
            (await api(`/admin/restaurant/${own}/inventory/items/${id}/movements`, {method: 'POST',
                body: JSON.stringify({movement_type: 'received', quantity: '1'})})).status,
        ]""", [second_restaurant, other, theirs])
    assert statuses == [404, 404] and _db_item(theirs)["quantity"] == "5"


def test_expired_session_signs_out_safely(context, second_restaurant):
    owner = _user(second_restaurant, "owner")
    item_id = _item(second_restaurant, "Butter")
    page = _open(context, owner)
    _wait_items(page)
    db = SessionLocal()
    for row in db.query(models.AdminSession).filter_by(admin_user_id=owner["id"]).all():
        row.revoked_at = datetime.now(timezone.utc).replace(tzinfo=None)
    db.commit()
    db.close()
    _row(page, item_id).get_by_role("button", name="Record stock").click()
    page.fill("#inv-s-qty", "3")
    page.click("#inv-s-save")
    page.wait_for_selector("#login-view", state="visible")
    assert "Your session has ended" in page.inner_text("#login-error")
    assert _db_item(item_id)["quantity"] == "5" and "Butter" not in page.inner_text("body")


def test_staff_text_is_shown_as_text_never_html(context, second_restaurant):
    owner = _user(second_restaurant, "owner")
    item_id = _item(second_restaurant, XSS, category=XSS, supplier_name=XSS, sku="X<1>")
    _menu_item(second_restaurant, XSS)
    page = _open(context, owner)
    _wait_items(page)
    assert _row(page, item_id).inner_text().count(XSS) >= 3
    page.click('[data-view="menu"]')
    page.wait_for_selector("#inv-menu .inv-row")
    page.click('[data-view="history"]')
    page.wait_for_selector("#inv-history .inv-row")
    assert page.locator("#panel-inventory img, #panel-inventory b").count() == 0
    page.wait_for_timeout(200)
    assert page.evaluate("window.__pwned") is None


def test_phone_layout(browser, second_restaurant):
    owner = _user(second_restaurant, "owner")
    _item(second_restaurant, "Butter", quantity="1", minimum="2", supplier_name="Dairy Co")
    _item(second_restaurant, "A very long ingredient name that must wrap nicely on a small phone screen")
    ctx = browser.new_context(ignore_https_errors=True, viewport={"width": 390, "height": 844},
                              device_scale_factor=2, is_mobile=True, has_touch=True)
    ctx.route("https://cdn.paddle.com/**", lambda route: route.abort())
    try:
        page = _open(ctx, owner)
        _wait_items(page)
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1")
        assert page.locator("[data-act='stock']").first.bounding_box()["height"] >= 38
        _shot(page, "inventory-stock-mobile")
        page.click('[data-view="history"]')
        page.wait_for_selector("#inv-history .inv-row")
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1")
    finally:
        ctx.close()
