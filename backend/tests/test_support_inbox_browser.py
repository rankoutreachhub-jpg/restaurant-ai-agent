"""
Receptionist Task 13 — the Support inbox (frontend/admin.html, "Support"
tab) in real Chromium, on the production-like two-host harness of
tests/test_phase1_cross_host_browser.py (unmodified page on
https://jantarai.com, real API on https://api.jantarai.com, loopback only;
real sessions, CSRF, roles, tenant scoping). Cases are seeded in the test
database; email sending is replaced by an in-process recorder.
"""

import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import test_phase1_cross_host_browser as base
from app import config, email_client, models
from app.database import SessionLocal
from phase1_support import create_password_user, unique_email

tls_files = base.tls_files              # re-exported module fixtures
two_host_servers = base.two_host_servers
browser = base.browser
context = base.context

PASSWORD = base.PASSWORD
SCREENSHOT_DIR = Path("/tmp/claude-0/s/765481612860/scratchpad/screenshots")
XSS = '<img src=x onerror="window.__pwned=1"><b>bold</b>'


def _now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


@pytest.fixture()
def mail(monkeypatch):
    monkeypatch.setattr(config, "RESEND_API_KEY", "re_test_0000000000000000000000")
    monkeypatch.setattr(config, "EMAIL_FROM", "support@example.test")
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


def _case(restaurant_id, *, subject="Cold soup, wants a manager", name="Casey Customer", status="new",
          priority="normal", category="complaint", channel="widget", email="casey@example.com",
          customer_text="My soup was cold", note=None, reply=None, hours_since_customer=1):
    db = SessionLocal()
    conv = models.Conversation(restaurant_id=restaurant_id, public_token=secrets.token_urlsafe(24), channel=channel,
                               external_id="+447912000001" if channel == "whatsapp" else None)
    db.add(conv)
    db.flush()
    db.add(models.Message(conversation_id=conv.id, role="user", content=customer_text, triggered_tool_call=False,
                          created_at=_now() - timedelta(hours=hours_since_customer)))
    db.add(models.Message(conversation_id=conv.id, role="assistant", content="I've passed this to the team.",
                          triggered_tool_call=True))
    case = models.SupportCase(restaurant_id=restaurant_id, conversation_id=conv.id, channel=channel, subject=subject,
                              category=category, priority=priority, status=status, customer_name=name,
                              customer_phone="07700 900123", customer_email=email, initial_message=customer_text)
    db.add(case)
    db.flush()
    db.add(models.SupportCaseMessage(case_id=case.id, kind="customer", body=customer_text))
    if note:
        db.add(models.SupportCaseMessage(case_id=case.id, kind="internal_note", body=note))
    if reply:
        db.add(models.SupportCaseMessage(case_id=case.id, kind="staff_reply", body=reply, delivery_status="sent",
                                         delivery_channel="email"))
    db.add(models.SupportCaseEvent(case_id=case.id, event_type="status", to_value=status, actor_type="customer"))
    db.commit()
    case_id = case.id
    db.close()
    return case_id


def _db_case(case_id):
    db = SessionLocal()
    try:
        case = db.get(models.SupportCase, case_id)
        return {"status": case.status, "priority": case.priority, "assigned": case.assigned_admin_user_id,
                "version": case.version, "messages": [(m.kind, m.body, m.delivery_status) for m in case.messages]}
    finally:
        db.close()


def _open(context, user, *, restaurant_id=None, wait=True):
    page = context.new_page()
    base._sign_in(page, user)
    if restaurant_id is not None:
        page.select_option("#restaurant-select", str(restaurant_id))
    page.click('#tabs button[data-tab="support"]')
    if wait:
        page.wait_for_function("() => { const l = document.getElementById('support-list');"
                               " return l && !l.hasAttribute('aria-busy'); }")
    return page


def _select(page, case_id):
    page.click(f'.support-item[data-case-id="{case_id}"]')
    page.wait_for_selector(f'.support-detail[data-case-id="{case_id}"]')


def _wait_status(page, case_id, label):
    page.wait_for_function(
        "([id, label]) => { const el = document.querySelector("
        "`.support-detail[data-case-id='${id}'] .support-status`); return !!el && el.textContent === label; }",
        arg=[case_id, label])


def _shot(page, name):
    SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(SCREENSHOT_DIR / f"{name}.png"), full_page=True)


# --- List, detail, thread -------------------------------------------------------------

def test_inbox_lists_cases_and_shows_the_full_case(context, second_restaurant, mail):
    owner = _user(second_restaurant, "owner")
    urgent = _case(second_restaurant, subject="Allergic reaction", priority="urgent", category="allergy_or_safety")
    case_id = _case(second_restaurant, note="Regular customer — be generous", reply="Sorry about that!")
    page = _open(context, owner)

    items = page.locator(".support-item")
    assert items.count() == 2 and items.first.get_attribute("data-case-id") == str(urgent)   # urgent first
    assert page.inner_text("#support-count") == "2"
    item = page.locator(f'.support-item[data-case-id="{case_id}"]').inner_text()
    for expected in (f"SC-{case_id}", "Cold soup, wants a manager", "Casey Customer", "Website widget",
                     "Complaint", "normal", "New"):
        assert expected in item, expected
    _select(page, case_id)
    detail = page.locator(".support-detail")
    assert "casey@example.com" in detail.inner_text() and "07700 900123" in detail.inner_text()
    note = page.locator('.support-msg[data-kind="internal_note"]')
    assert "Internal note — not visible to the customer" in note.inner_text()
    assert "Sent to the customer" in page.locator('.support-msg[data-kind="staff_reply"]').inner_text()
    page.click("#support-transcript summary")
    assert "I've passed this to the team." in page.inner_text("#support-transcript")
    _shot(page, "support-inbox-desktop")


def test_staff_reply_and_internal_note(context, second_restaurant, mail):
    owner = _user(second_restaurant, "owner")
    case_id = _case(second_restaurant)
    page = _open(context, owner)
    _select(page, case_id)
    page.fill("#support-compose-text", "We'll replace your soup on your next visit.")
    page.click("#support-send-reply")
    page.wait_for_selector("#support-notice .notice-banner")
    page.wait_for_function("() => [...document.querySelectorAll('.support-msg[data-kind=\"staff_reply\"]')]"
                           ".some(m => m.textContent.includes('Sent to the customer'))")
    page.fill("#support-compose-text", "Customer seemed upset; check with chef.")
    page.click("#support-add-note")
    page.wait_for_selector('.support-msg[data-kind="internal_note"]')
    stored = _db_case(case_id)["messages"]
    assert ("staff_reply", "We'll replace your soup on your next visit.", "sent") in stored
    assert ("internal_note", "Customer seemed upset; check with chef.", None) in stored
    assert [m["to_email"] for m in mail] == ["casey@example.com"]              # the note was never sent
    assert "check with chef" not in mail[0]["text"]


def test_status_assignment_and_priority(context, second_restaurant, mail):
    owner = _user(second_restaurant, "owner")
    manager = _user(second_restaurant, "manager")
    case_id = _case(second_restaurant)
    page = _open(context, owner)
    _select(page, case_id)
    page.get_by_role("button", name="Start working").click()
    _wait_status(page, case_id, "In progress")
    page.select_option("#support-assign", str(manager["id"]))
    page.wait_for_function("(label) => { const m = document.querySelector('.support-meta');"
                           " return !!m && m.textContent.includes('Assigned: ' + label); }", arg=manager["email"])
    page.select_option("#support-priority-set", "high")
    page.wait_for_function("() => document.getElementById('support-notice').textContent.includes('Priority updated')")
    page.get_by_role("button", name="Resolve", exact=True).click()
    page.wait_for_selector('.support-msg[data-kind="customer_update"]')
    page.get_by_role("button", name="Reopen", exact=True).click()
    _wait_status(page, case_id, "Open")
    stored = _db_case(case_id)
    assert (stored["status"], stored["priority"], stored["assigned"]) == ("open", "high", manager["id"])
    assert any("marked as resolved" in m["text"] for m in mail)


def test_a_stale_view_gets_a_conflict_and_reloads(context, second_restaurant):
    owner = _user(second_restaurant, "owner")
    case_id = _case(second_restaurant)
    page = _open(context, owner)
    _select(page, case_id)
    db = SessionLocal()
    case = db.get(models.SupportCase, case_id)
    case.status, case.version = "in_progress", case.version + 1           # someone else, meanwhile
    db.commit()
    db.close()
    page.get_by_role("button", name="Mark open").click()
    page.wait_for_selector("#support-notice .error-banner")
    assert "changed by someone else" in page.inner_text("#support-notice")
    _wait_status(page, case_id, "In progress")
    assert _db_case(case_id)["status"] == "in_progress"


# --- Filters, search, states -------------------------------------------------------------

def test_search_filters_and_empty_states(context, second_restaurant):
    owner = _user(second_restaurant, "owner")
    soup = _case(second_restaurant, name="Sally Soup")
    _case(second_restaurant, name="Bob Booking", category="booking_issue", subject="Booking mix-up")
    done = _case(second_restaurant, name="Done Dan", status="resolved")
    page = _open(context, owner)
    assert page.locator(".support-item").count() == 2
    page.fill("#support-search", "sally")
    page.wait_for_function("() => document.querySelectorAll('.support-item').length === 1")
    assert page.locator(".support-item").first.get_attribute("data-case-id") == str(soup)
    page.fill("#support-search", "nobody-matches-this")
    page.wait_for_selector("#support-empty")
    assert "No support cases match these filters" in page.inner_text("#support-empty")
    page.fill("#support-search", "")
    page.select_option("#support-category", "booking_issue")
    page.wait_for_function("() => document.querySelectorAll('.support-item').length === 1")
    page.select_option("#support-category", "")
    page.click('[data-group="done"]')
    page.wait_for_selector(f'.support-item[data-case-id="{done}"]')
    assert page.locator(".support-item").count() == 1


def test_loading_and_error_states(context, second_restaurant):
    owner = _user(second_restaurant, "owner")
    _case(second_restaurant)
    page = context.new_page()
    held = []
    matcher = lambda url: "/support/cases?" in url   # noqa: E731
    page.route(matcher, held.append)
    base._sign_in(page, owner)
    page.click('#tabs button[data-tab="support"]')
    page.wait_for_selector("#support-list[aria-busy='true']")
    assert "Loading support cases" in page.inner_text("#support-list")
    for route in held:
        route.fulfill(status=500, content_type="application/json", body='{"detail": "Something broke on our side."}')
    page.unroute(matcher)
    page.wait_for_selector("#support-list .error-banner")
    assert "Something broke on our side." in page.inner_text("#support-list")


def test_empty_inbox(context, second_restaurant):
    owner = _user(second_restaurant, "owner")
    page = _open(context, owner)
    assert "No open support cases" in page.inner_text("#support-empty")
    assert page.locator("#support-count").is_hidden()


# --- Permissions, tenancy, session ----------------------------------------------------------

def test_platform_support_reads_but_cannot_change(context, second_restaurant):
    support_admin = _user(None, platform_role="support_admin")
    case_id = _case(second_restaurant)
    page = _open(context, support_admin, restaurant_id=second_restaurant)
    _select(page, case_id)
    assert page.locator("#support-readonly").is_visible()
    assert page.locator(".support-controls, #support-compose-text").count() == 0
    status = page.evaluate(
        "async ([r, c]) => (await api(`/admin/restaurant/${r}/support/cases/${c}/status`, {method: 'POST',"
        " body: JSON.stringify({to_status: 'open', expected_version: 1})})).status", [second_restaurant, case_id])
    assert status == 403 and _db_case(case_id)["status"] == "new"


@pytest.mark.parametrize("role", ["kitchen_staff", "accountant"])
def test_roles_without_support_access_see_nothing(context, second_restaurant, role):
    user = _user(second_restaurant, role)
    _case(second_restaurant, subject="Private complaint")
    page = _open(context, user)
    assert "can't view support cases" in page.inner_text("#support-list")
    assert "Private complaint" not in page.content()
    assert page.locator("#support-count").is_hidden()


def test_another_restaurants_cases_never_appear(context, second_restaurant, client, admin_headers):
    owner = _user(second_restaurant, "owner")
    other = client.post("/admin/platform/restaurants", headers=admin_headers, json={
        "name": "Support Neighbour", "address": "1 S St", "phone": "0100", "email": "s@example.com",
    }).json()["restaurant"]["id"]
    theirs = _case(other, subject="Neighbour secret")
    page = _open(context, owner)
    page.evaluate("async (rid) => { currentRestaurantId = rid; supportState = null; await loadSupportTab(); }", other)
    assert "Neighbour secret" not in page.inner_text("body")
    statuses = page.evaluate(
        """async ([own, other, id]) => [
            (await api(`/admin/restaurant/${other}/support/cases`)).status,
            (await api(`/admin/restaurant/${other}/support/cases/${id}`)).status,
            (await api(`/admin/restaurant/${own}/support/cases/${id}`)).status,
            (await api(`/admin/restaurant/${own}/support/cases/${id}/messages`, {method: 'POST',
                body: JSON.stringify({kind: 'staff_reply', body: 'x'})})).status,
        ]""", [second_restaurant, other, theirs])
    assert statuses == [404, 404, 404, 404]


def test_expired_session_signs_out_safely(context, second_restaurant):
    owner = _user(second_restaurant, "owner")
    case_id = _case(second_restaurant)
    page = _open(context, owner)
    _select(page, case_id)
    db = SessionLocal()
    for row in db.query(models.AdminSession).filter_by(admin_user_id=owner["id"]).all():
        row.revoked_at = _now()
    db.commit()
    db.close()
    page.get_by_role("button", name="Mark open").click()
    page.wait_for_selector("#login-view", state="visible")
    assert "Your session has ended" in page.inner_text("#login-error")
    assert _db_case(case_id)["status"] == "new" and "Casey Customer" not in page.inner_text("body")


# --- Safety and WhatsApp window -------------------------------------------------------------

def test_customer_text_is_shown_as_text_never_html(context, second_restaurant):
    owner = _user(second_restaurant, "owner")
    case_id = _case(second_restaurant, subject=XSS, name=XSS, customer_text=XSS, note=XSS, reply=XSS, email=None)
    page = _open(context, owner)
    assert XSS in page.locator(f'.support-item[data-case-id="{case_id}"]').inner_text()
    _select(page, case_id)
    page.click("#support-transcript summary")
    assert page.locator("#panel-support img, #panel-support b, #panel-support script").count() == 0
    assert page.locator(".support-detail").inner_text().count(XSS) >= 5
    page.wait_for_timeout(200)
    assert page.evaluate("window.__pwned") is None


def test_whatsapp_window_is_shown_to_staff(context, second_restaurant, client, admin_headers, whatsapp_number):
    owner = _user(second_restaurant, "owner")
    whatsapp_number(second_restaurant, phone_number_id="1000000000777001", display_phone_number="+15550777001")
    closed = _case(second_restaurant, channel="whatsapp", hours_since_customer=30, email=None)
    page = _open(context, owner)
    _select(page, closed)
    assert "24-hour reply window has closed" in page.inner_text("#support-window")


def test_tablet_and_phone_layout(browser, second_restaurant):
    owner = _user(second_restaurant, "owner")
    case_id = _case(second_restaurant, reply="We're on it", note="Internal only")
    ctx = browser.new_context(ignore_https_errors=True, viewport={"width": 390, "height": 844},
                              device_scale_factor=2, is_mobile=True, has_touch=True)
    ctx.route("https://cdn.paddle.com/**", lambda route: route.abort())
    try:
        page = _open(ctx, owner)
        _select(page, case_id)
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1")
        list_box = page.locator("#support-list").bounding_box()
        detail_box = page.locator("#support-detail").bounding_box()
        assert detail_box["y"] > list_box["y"]                            # stacked on a phone
        assert page.locator("#support-send-reply").bounding_box()["height"] >= 38
        _shot(page, "support-inbox-mobile")
    finally:
        ctx.close()
