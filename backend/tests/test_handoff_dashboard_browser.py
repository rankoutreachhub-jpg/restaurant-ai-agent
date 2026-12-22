"""
Receptionist Task 5 — the "Needs attention" staff-handoff section of the
admin dashboard (frontend/admin.html, Conversations tab), in real Chromium.

Uses the production-like two-host harness from
tests/test_phase1_cross_host_browser.py: the unmodified page on
https://jantarai.com talking to the real API on https://api.jantarai.com
(both local, loopback only, no DNS), signed in with a real session cookie
and CSRF token. Role checks, tenant scoping and the resolve endpoint are
the real backend's; handoff rows are seeded directly in the test database.
"""

import secrets
from datetime import datetime, timedelta
from pathlib import Path

import pytest

import test_phase1_cross_host_browser as base
from app import models
from app.database import SessionLocal
from phase1_support import create_password_user, unique_email

tls_files = base.tls_files              # re-exported module fixtures
two_host_servers = base.two_host_servers
browser = base.browser
context = base.context

API = base.API
PASSWORD = base.PASSWORD
SCREENSHOT_DIR = Path("/tmp/claude-0/s/765481612860/scratchpad/screenshots")
XSS_SUMMARY = '<img src=x onerror="window.__pwned=1">Customer says <b>soup</b> was cold <script>window.__pwned=2</script>'
XSS_MESSAGE = '<svg onload="window.__pwned=3"></svg>I want a refund & a manager'


# --- Seeding ---------------------------------------------------------------

def _user(restaurant_id, role, platform_role=None):
    db = SessionLocal()
    email = unique_email(role or platform_role)
    restaurant_roles = [(restaurant_id, role)] if role else []
    user_id = create_password_user(db, email, PASSWORD, restaurant_roles=restaurant_roles, platform_role=platform_role)
    db.close()
    return {"email": email, "id": user_id, "restaurant_id": restaurant_id}


def _conversation(restaurant_id, *, open_handoff=True, summary="Customer wants to speak to a manager.",
                  reason="complaint", email_status="sent", channel="widget", minutes_ago=5,
                  messages=(("user", "Hi, my order was wrong"), ("assistant", "I've let the team know."))):
    db = SessionLocal()
    flagged = datetime(2026, 12, 22, 10, 0) - timedelta(minutes=minutes_ago)
    conv = models.Conversation(
        restaurant_id=restaurant_id, public_token=secrets.token_urlsafe(24), channel=channel,
        needs_attention=open_handoff, handoff_count=1 if (open_handoff or summary) else 0,
        handoff_reason=reason if summary else None, handoff_summary=summary,
        handoff_requested_at=flagged if summary else None, handoff_email_status=email_status if summary else None,
        handoff_resolved_at=None if open_handoff or not summary else flagged + timedelta(minutes=1),
    )
    db.add(conv)
    db.flush()
    for role, content in messages:
        db.add(models.Message(conversation_id=conv.id, role=role, content=content, triggered_tool_call=role == "assistant"))
    db.commit()
    conv_id = conv.id
    db.close()
    return conv_id


def _needs_attention(conv_id):
    db = SessionLocal()
    try:
        return db.get(models.Conversation, conv_id).needs_attention
    finally:
        db.close()


def _new_restaurant(client, admin_headers, name="Other Bistro"):
    r = client.post("/admin/platform/restaurants",
                    json={"name": name, "address": "2 B St", "phone": "0200", "email": "other@example.com"},
                    headers=admin_headers)
    assert r.status_code in (200, 201), r.text
    return r.json()["restaurant"]["id"]


# --- Page helpers ----------------------------------------------------------

def _open(context, user, *, restaurant_id=None, wait="settled"):
    page = context.new_page()
    base._sign_in(page, user)
    if restaurant_id is not None:
        page.select_option("#restaurant-select", str(restaurant_id))
    page.click('#tabs button[data-tab="conversations"]')
    if wait == "settled":
        page.wait_for_function(
            "() => { const b = document.getElementById('needs-attention-body');"
            " return b && !b.hasAttribute('aria-busy'); }")
    return page


def _cards(page):
    return page.locator("#needs-attention .handoff")


def _screenshot(page, name):
    SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(SCREENSHOT_DIR / f"{name}.png"), full_page=True)


# --- Open list, safe rendering, transcript -----------------------------------

def test_open_handoffs_are_listed_with_all_details(context, second_restaurant):
    owner = _user(second_restaurant, "owner")
    older = _conversation(second_restaurant, minutes_ago=30, reason="allergy_or_safety",
                          summary="Asks whether the curry contains peanuts.", email_status="no_verified_recipient",
                          channel="web")
    newer = _conversation(second_restaurant, minutes_ago=5)
    _conversation(second_restaurant, open_handoff=False)                   # resolved: not listed
    _conversation(second_restaurant, open_handoff=False, summary=None)     # normal: not listed

    page = _open(context, owner)

    cards = _cards(page)
    assert cards.count() == 2
    first, second = cards.nth(0), cards.nth(1)                              # oldest request first
    assert first.get_attribute("data-conversation-id") == str(older)
    assert f"Conversation #{older}" in first.inner_text()
    assert first.locator(".handoff-reason").inner_text() == "Allergy, health or safety"
    assert first.locator(".handoff-summary").inner_text() == "Asks whether the curry contains peanuts."
    assert first.locator(".handoff-channel").inner_text() == "Website chat"
    assert first.locator(".handoff-email").inner_text() == "Dashboard only — no staff email on file"
    assert first.locator(".handoff-time").inner_text().startswith("Flagged ")
    assert "2026" in first.locator(".handoff-time").inner_text()
    assert second.get_attribute("data-conversation-id") == str(newer)
    assert second.locator(".handoff-email").inner_text() == "Staff emailed"
    assert second.locator(".handoff-channel").inner_text() == "Website widget"
    assert page.inner_text("#handoff-count") == "2"
    # The full list marks the flagged conversations too.
    page.wait_for_selector("#conversation-list table")
    assert page.locator("#conversation-list .status-pill.critical").count() == 2
    _screenshot(page, "needs-attention-desktop")


def test_untrusted_text_is_shown_as_text_never_as_html(context, second_restaurant):
    owner = _user(second_restaurant, "owner")
    conv = _conversation(second_restaurant, summary=XSS_SUMMARY, reason="<i>complaint</i>",
                         email_status="<b>sent</b>", channel="<u>widget</u>",
                         messages=(("user", XSS_MESSAGE), ("assistant", "<a href='javascript:alert(1)'>click</a>")))
    page = _open(context, owner)

    card = _cards(page).first
    assert card.locator(".handoff-summary").inner_text() == XSS_SUMMARY     # literally, as text
    assert card.locator(".handoff-reason").inner_text() == "<i>complaint</i>"
    assert card.locator(".handoff-email").inner_text() == "<b>sent</b>"
    assert card.locator(".handoff-channel").inner_text() == "<u>widget</u>"
    assert page.locator("#needs-attention img, #needs-attention script, #needs-attention b, "
                        "#needs-attention i, #needs-attention u").count() == 0

    card.locator("[data-view-conversation]").click()
    page.wait_for_selector("#conversation-transcript")
    transcript = page.locator("#conversation-transcript")
    assert XSS_MESSAGE in transcript.inner_text()
    assert transcript.locator("svg, a, script").count() == 0
    page.wait_for_timeout(200)
    assert page.evaluate("window.__pwned") is None
    assert f"Conversation #{conv}" in transcript.inner_text()


def test_staff_can_read_the_full_transcript(context, second_restaurant):
    front_desk = _user(second_restaurant, "front_desk")
    conv = _conversation(second_restaurant, messages=(
        ("user", "Do you have gluten-free bread?"),
        ("assistant", "I don't have that information — I've logged it for the team."),
        ("user", "Thanks, please call me back."),
    ))
    page = _open(context, front_desk)

    _cards(page).first.locator("[data-view-conversation]").click()
    page.wait_for_selector("#conversation-transcript .msg")

    messages = page.locator("#conversation-transcript .msg")
    assert messages.count() == 3
    assert "Do you have gluten-free bread?" in messages.nth(0).inner_text()
    assert "customer" in messages.nth(0).locator(".meta").inner_text()
    assert "assistant" in messages.nth(1).locator(".meta").inner_text()
    assert "Thanks, please call me back." in messages.nth(2).inner_text()
    assert f"Conversation #{conv}" in page.inner_text("#conversation-transcript h2")


# --- Empty, loading and error states -----------------------------------------

def test_empty_state(context, second_restaurant):
    owner = _user(second_restaurant, "owner")
    _conversation(second_restaurant, open_handoff=False, summary=None)
    page = _open(context, owner)
    assert page.locator("#needs-attention-empty").is_visible()
    assert "Nothing needs attention right now" in page.inner_text("#needs-attention-empty")
    assert _cards(page).count() == 0
    assert page.locator("#handoff-count").is_hidden()


def test_loading_state_is_shown_until_the_list_arrives(context, second_restaurant):
    owner = _user(second_restaurant, "owner")
    _conversation(second_restaurant)
    page = context.new_page()
    held = []
    matcher = lambda url: "needs_attention=true" in url   # noqa: E731  (one reference: route + unroute)
    page.route(matcher, held.append)                       # hold the request: the UI must say it's loading
    base._sign_in(page, owner)
    page.click('#tabs button[data-tab="conversations"]')

    page.wait_for_selector("#needs-attention-body[aria-busy='true']")
    assert page.inner_text("#needs-attention-body") == "Loading…"
    assert _cards(page).count() == 0
    for route in held:
        route.continue_()
    page.unroute(matcher)
    page.wait_for_selector("#needs-attention .handoff")
    assert _cards(page).count() == 1


def test_server_error_shows_an_error_and_retry_recovers(context, second_restaurant):
    owner = _user(second_restaurant, "owner")
    _conversation(second_restaurant)
    page = context.new_page()
    matcher = lambda url: "needs_attention=true" in url   # noqa: E731
    page.route(matcher, lambda route: route.fulfill(status=500, content_type="application/json",
                                                    body='{"detail": "Something went wrong on our side."}'))
    base._sign_in(page, owner)
    page.click('#tabs button[data-tab="conversations"]')
    page.wait_for_selector("#needs-attention-retry")
    assert "Something went wrong on our side." in page.inner_text("#needs-attention-body")
    assert _cards(page).count() == 0

    page.unroute(matcher)
    page.click("#needs-attention-retry")
    page.wait_for_selector("#needs-attention .handoff")
    assert _cards(page).count() == 1


def test_network_failure_shows_a_connection_error(context, second_restaurant):
    owner = _user(second_restaurant, "owner")
    page = context.new_page()
    base._sign_in(page, owner)
    page.route(lambda url: "needs_attention=true" in url, lambda route: route.abort())
    page.click('#tabs button[data-tab="conversations"]')
    page.wait_for_selector("#needs-attention-retry")
    assert "check your connection" in page.inner_text("#needs-attention-body")
    assert page.locator("#app-view").is_visible()          # a network error never signs out


# --- Resolve -----------------------------------------------------------------

def test_resolve_marks_it_done_and_refreshes_the_list(context, second_restaurant):
    manager = _user(second_restaurant, "manager")
    first = _conversation(second_restaurant, minutes_ago=20)
    second = _conversation(second_restaurant, minutes_ago=10)
    page = _open(context, manager)
    assert _cards(page).count() == 2 and page.inner_text("#handoff-count") == "2"

    page.locator(f'.handoff[data-conversation-id="{first}"] [data-resolve]').click()
    page.wait_for_selector("#needs-attention-notice .notice-banner")

    assert page.inner_text("#needs-attention-notice") == f"Conversation #{first} marked as resolved."
    page.wait_for_function("() => document.querySelectorAll('#needs-attention .handoff').length === 1")
    assert _cards(page).first.get_attribute("data-conversation-id") == str(second)
    assert page.inner_text("#handoff-count") == "1"
    assert _needs_attention(first) is False and _needs_attention(second) is True
    db = SessionLocal()
    try:
        assert db.query(models.AuditEvent).filter_by(action="conversation.handoff_resolved",
                                                     restaurant_id=second_restaurant).count() == 1
    finally:
        db.close()

    page.locator("[data-resolve]").click()
    page.wait_for_selector("#needs-attention-empty")
    assert page.locator("#handoff-count").is_hidden()


def test_resolve_failure_keeps_the_item_and_explains(context, second_restaurant):
    owner = _user(second_restaurant, "owner")
    conv = _conversation(second_restaurant)
    page = _open(context, owner)
    page.route(lambda url: url.endswith("/resolve-handoff"), lambda route: route.abort())
    page.locator("[data-resolve]").click()
    page.wait_for_selector("#needs-attention-notice .error-banner")
    assert "Nothing was changed" in page.inner_text("#needs-attention-notice")
    button = page.locator("[data-resolve]")
    assert button.is_enabled() and button.inner_text() == "Mark resolved"
    assert _needs_attention(conv) is True


# --- Permissions -------------------------------------------------------------

@pytest.mark.parametrize("role", ["owner", "manager", "front_desk"])
def test_managing_roles_see_the_resolve_button(context, second_restaurant, role):
    user = _user(second_restaurant, role)
    _conversation(second_restaurant)
    page = _open(context, user)
    assert page.locator("[data-resolve]").count() == 1
    assert page.locator("#needs-attention-readonly").count() == 0


def test_read_only_platform_support_can_read_but_not_resolve(context, second_restaurant):
    support = _user(None, None, platform_role="support_admin")
    conv = _conversation(second_restaurant)
    page = _open(context, support, restaurant_id=second_restaurant)
    assert _cards(page).count() == 1
    assert page.locator("[data-resolve]").count() == 0
    assert page.locator("#needs-attention-readonly").is_visible()
    # Even calling the endpoint directly from the page is refused by the server.
    status = page.evaluate(
        "async ([r, c]) => (await api(`/admin/restaurant/${r}/conversations/${c}/resolve-handoff`, {method: 'POST'})).status",
        [second_restaurant, conv])
    assert status == 403
    assert _needs_attention(conv) is True


@pytest.mark.parametrize("role", ["kitchen_staff", "waiter", "accountant"])
def test_roles_without_conversation_access_see_no_handoffs(context, second_restaurant, role):
    user = _user(second_restaurant, role)
    _conversation(second_restaurant, summary="Private complaint details")
    page = _open(context, user)
    assert "can't view conversations" in page.inner_text("#needs-attention-body")
    assert "Private complaint details" not in page.content()
    assert page.locator("#handoff-count").is_hidden()


def test_role_removed_while_the_page_is_open_is_refused_by_the_server(context, second_restaurant):
    user = _user(second_restaurant, "front_desk")
    conv = _conversation(second_restaurant)
    page = _open(context, user)
    db = SessionLocal()
    grant = db.query(models.AdminRestaurantAccess).filter_by(admin_user_id=user["id"]).one()
    grant.role = "waiter"                       # demoted in another tab / by the owner
    db.commit()
    db.close()

    page.locator("[data-resolve]").click()
    page.wait_for_selector("#needs-attention-notice .error-banner")
    assert "can't mark conversations resolved" in page.inner_text("#needs-attention-notice")
    assert _needs_attention(conv) is True


# --- Session expiry ----------------------------------------------------------

def test_expired_session_signs_out_safely_without_changing_anything(context, second_restaurant):
    owner = _user(second_restaurant, "owner")
    conv = _conversation(second_restaurant)
    page = _open(context, owner)
    db = SessionLocal()
    for row in db.query(models.AdminSession).filter_by(admin_user_id=owner["id"]).all():
        row.revoked_at = datetime.utcnow()     # session ended server-side (expiry / sign-out elsewhere)
    db.commit()
    db.close()

    page.locator("[data-resolve]").click()
    page.wait_for_selector("#login-view", state="visible")

    assert page.locator("#app-view").is_hidden()
    assert "Your session has ended" in page.inner_text("#login-error")
    assert page.locator("#handoff-count").is_hidden()
    assert _needs_attention(conv) is True
    assert "Customer wants to speak to a manager." not in page.inner_text("body")


# --- Cross-restaurant isolation ----------------------------------------------

def test_another_restaurants_handoffs_are_never_shown_or_resolvable(context, second_restaurant, client, admin_headers):
    owner = _user(second_restaurant, "owner")
    other = _new_restaurant(client, admin_headers)
    theirs = _conversation(other, summary="Other restaurant's private complaint")
    page = _open(context, owner)

    assert page.locator(f'#restaurant-select option[value="{other}"]').count() == 0
    # Forcing the page onto the other restaurant's id: refused, nothing leaks.
    page.evaluate("async (rid) => { currentRestaurantId = rid; await loadConversationsTab(); }", other)
    page.wait_for_function(
        "() => { const b = document.getElementById('needs-attention-body'); return b && !b.hasAttribute('aria-busy'); }")
    assert "Other restaurant's private complaint" not in page.inner_text("body")
    assert page.locator("#needs-attention-retry").is_visible()
    statuses = page.evaluate(
        """async ([own, other, conv]) => [
            (await api(`/admin/restaurant/${other}/conversations?needs_attention=true`)).status,
            (await api(`/admin/restaurant/${other}/conversations/${conv}/resolve-handoff`, {method: 'POST'})).status,
            (await api(`/admin/restaurant/${own}/conversations/${conv}/resolve-handoff`, {method: 'POST'})).status,
            (await api(`/admin/restaurant/${other}/conversations/${conv}/messages`)).status,
        ]""", [second_restaurant, other, theirs])
    assert statuses == [404, 404, 404, 404]
    assert _needs_attention(theirs) is True


def test_switching_restaurants_shows_each_restaurants_own_handoffs(context, second_restaurant, client, admin_headers):
    owner = _user(second_restaurant, "owner")
    other = _new_restaurant(client, admin_headers, "Second Site")
    db = SessionLocal()
    db.add(models.AdminRestaurantAccess(admin_user_id=owner["id"], restaurant_id=other, role="owner"))
    db.commit()
    db.close()
    mine = _conversation(second_restaurant, summary="First site issue")
    theirs = _conversation(other, summary="Second site issue")

    page = _open(context, owner, restaurant_id=second_restaurant)
    assert _cards(page).first.get_attribute("data-conversation-id") == str(mine)
    page.select_option("#restaurant-select", str(other))
    page.wait_for_selector(f'.handoff[data-conversation-id="{theirs}"]')
    assert "First site issue" not in page.inner_text("#needs-attention")


# --- Mobile ------------------------------------------------------------------

def test_mobile_layout_has_no_horizontal_scroll(browser, second_restaurant):
    owner = _user(second_restaurant, "owner")
    _conversation(second_restaurant, summary="A long summary " * 20)
    ctx = browser.new_context(ignore_https_errors=True, viewport={"width": 390, "height": 844},
                              device_scale_factor=2, is_mobile=True, has_touch=True)
    ctx.route("https://cdn.paddle.com/**", lambda route: route.abort())
    try:
        page = _open(ctx, owner)
        card = _cards(page).first
        assert card.is_visible()
        box = card.bounding_box()
        assert box["x"] >= 0 and box["x"] + box["width"] <= 390
        assert page.evaluate("document.querySelector('#needs-attention').scrollWidth <= "
                             "document.querySelector('#needs-attention').clientWidth")
        resolve = page.locator("[data-resolve]").bounding_box()
        assert resolve["height"] >= 36                       # comfortable tap target
        _screenshot(page, "needs-attention-mobile")
    finally:
        ctx.close()
