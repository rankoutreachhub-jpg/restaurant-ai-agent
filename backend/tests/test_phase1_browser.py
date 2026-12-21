"""
Real-browser (Chromium) tests for the Phase 1 account pages and the
dashboard's session mode.

Topology: the static frontend is served from http://127.0.0.1:3000 (an
allowed, credential-safe origin) and the API from another port on the
SAME host; window.JANTAR_API_BASE points the pages at the test API.
This exercises the pages, flows and same-site cookie sending, but it is
NOT a faithful model of production's two HOSTS: cookies are not isolated
by port, so here page JavaScript could see the API's non-HttpOnly
cookies. Cross-host cookie isolation and CSRF-token delivery are proven
separately, with real https://jantarai.com and https://api.jantarai.com
hosts, in tests/test_phase1_cross_host_browser.py.

Emails go to FakeResend (no real email). Paddle's CDN is blocked here; the
checkout step is covered by the API tests, not this file.

Skipped (never "passed") when Playwright/Chromium are unavailable — same
convention as tests/test_widget_browser.py.
"""

import functools
import http.server
import os
import threading
import time
from pathlib import Path

import pytest

playwright_sync_api = pytest.importorskip("playwright.sync_api")
sync_playwright = playwright_sync_api.sync_playwright

import uvicorn

from app import models
from app.database import SessionLocal
from app.main import app as fastapi_app
from phase1_support import (
    FakeResend, configure_email, create_password_user, signup_until_paid, unique_email,
)

CHROMIUM_EXECUTABLE_PATH = os.environ.get(
    "CHROMIUM_EXECUTABLE_PATH", "/opt/pw-browsers/chromium-1194/chrome-linux/chrome"
)
FRONTEND_DIR = Path(__file__).resolve().parent.parent.parent / "frontend"
FRONTEND_ORIGIN = "http://127.0.0.1:3000"
PASSWORD = "browser test passphrase"


@pytest.fixture(scope="module")
def api_server():
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    server = uvicorn.Server(uvicorn.Config(fastapi_app, host="127.0.0.1", port=port, log_level="warning", ws="none"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started and time.time() < deadline:
        time.sleep(0.05)
    assert server.started
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(timeout=5)


@pytest.fixture(scope="module")
def frontend_server():
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(FRONTEND_DIR))
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 3000), handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield FRONTEND_ORIGIN
    httpd.shutdown()
    thread.join(timeout=5)


@pytest.fixture(scope="module")
def browser():
    if not Path(CHROMIUM_EXECUTABLE_PATH).exists():
        pytest.skip(f"no Chromium binary at {CHROMIUM_EXECUTABLE_PATH}")
    with sync_playwright() as p:
        b = p.chromium.launch(executable_path=CHROMIUM_EXECUTABLE_PATH, args=["--no-sandbox"])
        yield b
        b.close()


@pytest.fixture()
def page(browser, api_server, frontend_server):
    context = browser.new_context()
    context.add_init_script(f"window.JANTAR_API_BASE = {api_server!r};")
    pg = context.new_page()
    pg.route("https://cdn.paddle.com/**", lambda route: route.abort())
    pg.requested_urls = []
    pg.on("request", lambda request: pg.requested_urls.append(request.url))
    yield pg
    context.close()


@pytest.fixture()
def fake(monkeypatch):
    configure_email(monkeypatch)
    return FakeResend(monkeypatch)


def _db():
    return SessionLocal()


# --- Login -> dashboard (session mode) -> logout revokes server-side ---

def test_login_opens_dashboard_with_hardened_cookies_and_logout_revokes(page, frontend_server, second_restaurant):
    db = _db()
    email = unique_email()
    user_id = create_password_user(db, email, PASSWORD, restaurant_roles=[(second_restaurant, "owner")])
    db.close()

    page.goto(f"{frontend_server}/login.html")
    page.fill("#email", email)
    page.fill("#password", PASSWORD)
    page.click("#login-btn")
    page.wait_for_url(f"{frontend_server}/admin.html")
    page.wait_for_selector("#app-view", state="visible")
    assert page.inner_text("#role-badge") == "Restaurant Admin"
    assert page.locator("#restaurant-select option").count() == 1

    cookies = {c["name"]: c for c in page.context.cookies()}
    session_cookie = cookies["__Host-session"]
    assert session_cookie["httpOnly"] is True
    assert session_cookie["secure"] is True
    assert session_cookie["sameSite"] == "Lax"
    assert cookies["__Host-csrf_token"]["httpOnly"] is False
    # The session credential is invisible to page JavaScript.
    assert "__Host-session" not in page.evaluate("document.cookie")

    # A cookie-authenticated write through the dashboard's own api() helper
    # succeeds (it sends the X-CSRF-Token header); the same write without
    # the header is refused by the server.
    status = page.evaluate(
        "async (rid) => (await api(`/admin/restaurant/${rid}`, "
        "{method: 'PATCH', body: JSON.stringify({phone: '0222 333 4444'})})).status",
        second_restaurant,
    )
    assert status == 200
    no_csrf = page.evaluate(
        "async ([base, rid]) => (await fetch(`${base}/admin/restaurant/${rid}`, {method: 'PATCH', "
        "credentials: 'include', headers: {'Content-Type': 'application/json'}, "
        "body: JSON.stringify({phone: 'x'})})).status",
        [page.evaluate("window.JantarApi.base"), second_restaurant],
    )
    assert no_csrf == 403

    page.click("#logout-btn")
    page.wait_for_selector("#login-view", state="visible")
    page.wait_for_timeout(300)
    db = _db()
    sessions = db.query(models.AdminSession).filter_by(admin_user_id=user_id).all()
    assert sessions and all(s.revoked_at is not None for s in sessions)
    db.close()


def test_wrong_password_shows_generic_error_and_stays_on_login(page, frontend_server):
    page.goto(f"{frontend_server}/login.html")
    page.fill("#email", unique_email())
    page.fill("#password", "not the right password")
    page.click("#login-btn")
    page.wait_for_selector("#login-status.visible")
    assert "Invalid email or password." in page.inner_text("#login-status")
    assert page.url == f"{frontend_server}/login.html"


# --- Token pages: fragment stripped, never sent in a URL, GET never consumes ---

def _assert_token_never_in_any_request_url(page, token):
    assert not [u for u in page.requested_urls if token in u]


def test_verify_email_page_strips_token_and_requires_a_click(page, frontend_server, client, fake):
    from phase1_support import signup
    email = unique_email()
    signup(client, email)
    token = fake.last_token_for(email, "Confirm your email")

    page.goto(f"{frontend_server}/verify-email.html#token={token}")
    page.wait_for_selector("#confirm-view", state="visible")
    assert "#token" not in page.url
    assert page.evaluate("window.location.hash") == ""

    # Merely opening the link (as an email scanner would) consumed nothing.
    db = _db()
    row = db.query(models.PendingSignup).filter_by(owner_email=email).one()
    assert row.email_verified_at is None
    db.close()

    page.click("#confirm-btn")
    page.wait_for_url(f"{frontend_server}/plan-confirmation.html")
    page.wait_for_selector("#plan-view", state="visible")
    assert page.locator(".plan-option").count() == 3
    _assert_token_never_in_any_request_url(page, token)


def test_activation_page_end_to_end(page, frontend_server, client, fake):
    email = unique_email()
    signup_until_paid(client, fake, email)
    token = fake.last_token_for(email, "Activate your Jantar AI account")

    page.goto(f"{frontend_server}/activate.html#token={token}")
    page.wait_for_selector("#start-view", state="visible")
    assert "#token" not in page.url
    page.click("#continue-btn")
    page.wait_for_selector("#password-view", state="visible")
    assert email in page.inner_text("#summary-email")

    page.fill("#password", "short")
    page.fill("#password-confirm", "short")
    page.click("#activate-btn")
    assert "at least 12 characters" in page.inner_text("#activate-status")

    page.fill("#password", PASSWORD)
    page.fill("#password-confirm", PASSWORD)
    with page.expect_response(lambda r: r.url.endswith("/signup/activate") and r.request.method == "POST") as activation:
        page.click("#activate-btn")
    assert activation.value.status == 200
    assert activation.value.headers.get("cache-control") == "no-store"
    assert activation.value.headers.get("pragma") == "no-cache"
    page.wait_for_selector("#done-view", state="visible")
    assert any(c["name"] == "__Host-session" for c in page.context.cookies())
    _assert_token_never_in_any_request_url(page, token)

    page.click("#done-view a.btn")
    page.wait_for_selector("#app-view", state="visible")


def test_used_activation_link_shows_recovery_not_fake_success(page, frontend_server, client, fake):
    email = unique_email()
    signup_until_paid(client, fake, email)
    token = fake.last_token_for(email, "Activate your Jantar AI account")
    from phase1_support import activate
    assert activate(client, token, PASSWORD).status_code == 200

    page.goto(f"{frontend_server}/activate.html#token={token}")
    page.click("#continue-btn")
    page.wait_for_selector("#invalid-view", state="visible")


def test_reset_password_page_end_to_end(page, frontend_server, client, fake, second_restaurant):
    db = _db()
    email = unique_email()
    create_password_user(db, email, PASSWORD, restaurant_roles=[(second_restaurant, "owner")])
    db.close()
    client.post("/auth/request-password-reset", json={"email": email})
    token = fake.last_token_for(email, "Reset your Jantar AI password")

    page.goto(f"{frontend_server}/reset-password.html#token={token}")
    page.wait_for_selector("#reset-view", state="visible")
    assert "#token" not in page.url
    page.fill("#new-password", "a brand new browser passphrase")
    page.fill("#confirm-password", "a brand new browser passphrase")
    page.click("#reset-btn")
    page.wait_for_selector("#done-view", state="visible")
    _assert_token_never_in_any_request_url(page, token)


def test_signup_page_submits_and_shows_check_inbox(page, frontend_server, fake):
    email = unique_email()
    page.goto(f"{frontend_server}/signup.html?plan=pro")
    assert page.is_checked("input[name='plan'][value='pro']")
    page.fill("#restaurant-name", "Browser Bistro")
    page.fill("#owner-email", email)
    page.click("#submit-btn")
    page.wait_for_selector("#sent-view", state="visible")
    assert len(fake.dispatched_to(email)) == 1


def test_signup_page_honeypot_hidden_contact_email_separate_no_captcha_script(page, frontend_server, fake):
    """Review fixes M3/M4 in a real browser: the honeypot is not visible
    to people, the optional public contact email is stored separately
    from the private sign-in email, and no third-party CAPTCHA script is
    loaded while Turnstile is not configured."""
    email, contact = unique_email(), unique_email("contact")
    page.goto(f"{frontend_server}/signup.html")
    box = page.locator(".hp-field").bounding_box()
    assert box is not None and box["x"] + box["width"] <= 0, box  # rendered fully off-screen
    assert page.get_attribute(".hp-field", "aria-hidden") == "true"
    assert page.get_attribute("#website", "tabindex") == "-1"
    page.fill("#restaurant-name", "Contact Bistro")
    page.fill("#owner-email", email)
    page.fill("#contact-email", contact)
    page.click("#submit-btn")
    page.wait_for_selector("#sent-view", state="visible")
    assert page.locator("script[src*='challenges.cloudflare.com']").count() == 0
    db = SessionLocal()
    try:
        row = db.query(models.PendingSignup).filter_by(owner_email=email).one()
        assert db.get(models.Restaurant, row.restaurant_id).email == contact
    finally:
        db.close()


def test_token_pages_declare_no_referrer():
    for name in ("verify-email.html", "activate.html", "reset-password.html", "login.html",
                 "signup.html", "plan-confirmation.html"):
        html = (FRONTEND_DIR / name).read_text()
        assert '<meta name="referrer" content="no-referrer">' in html, name
        assert "noindex" in html, name
