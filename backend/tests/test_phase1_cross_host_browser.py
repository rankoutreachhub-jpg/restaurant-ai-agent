"""
Two-HOST cookie/CSRF behaviour in real Chromium, reproducing production:
frontend https://jantarai.com  ->  API https://api.jantarai.com.

Why a separate test: tests/test_phase1_browser.py serves frontend and API
from the same host (127.0.0.1) on different ports. Cookies are not
isolated by port, so in that topology page JavaScript CAN see the API's
non-HttpOnly cookies — it cannot prove anything about the real two-host
deployment. This file can.

How it stays local and safe:
  - Chromium maps the real names to loopback addresses
    (--host-resolver-rules: jantarai.com -> 127.0.0.2,
    api.jantarai.com -> 127.0.0.3) and runs with --no-proxy-server, so no
    request can leave the machine. No DNS is touched.
  - Both are served over local HTTPS (port 443, throwaway self-signed
    certificate; the context ignores certificate errors), so Secure and
    __Host- cookies behave exactly as in production.
  - Every response is checked to have come from the local servers.
  - The pages run unmodified, with their production default API host —
    no window.JANTAR_API_BASE override.

Skipped (never "passed") when Chromium, openssl, or port 443 on the
loopback aliases is unavailable.
"""

import functools
import http.server
import os
import shutil
import socket
import ssl
import subprocess
import threading
import time
from pathlib import Path

import pytest

playwright_sync_api = pytest.importorskip("playwright.sync_api")
sync_playwright = playwright_sync_api.sync_playwright

import uvicorn

from app import config, models
from app.database import SessionLocal
from app.main import app as fastapi_app
from phase1_support import create_password_user, unique_email

CHROMIUM_EXECUTABLE_PATH = os.environ.get(
    "CHROMIUM_EXECUTABLE_PATH", "/opt/pw-browsers/chromium-1194/chrome-linux/chrome"
)
FRONTEND_DIR = Path(__file__).resolve().parent.parent.parent / "frontend"
FRONTEND_IP, API_IP = "127.0.0.2", "127.0.0.3"
FRONTEND = "https://jantarai.com"
API = "https://api.jantarai.com"
PASSWORD = "cross host passphrase"
LOCAL_SERVER_HEADER = "jantar-local-test-frontend"


def _port_443_free(ip):
    s = socket.socket()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)  # same as the real servers
    try:
        s.bind((ip, 443))
        return True
    except OSError:
        return False
    finally:
        s.close()


@pytest.fixture(scope="module")
def tls_files(tmp_path_factory):
    if shutil.which("openssl") is None:
        pytest.skip("openssl not available")
    if not (_port_443_free(FRONTEND_IP) and _port_443_free(API_IP)):
        pytest.skip("port 443 on 127.0.0.2/127.0.0.3 not available")
    directory = tmp_path_factory.mktemp("tls")
    cert, key = directory / "cert.pem", directory / "key.pem"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
         "-keyout", str(key), "-out", str(cert), "-subj", "/CN=jantarai.com",
         "-addext", "subjectAltName=DNS:jantarai.com,DNS:api.jantarai.com"],
        check=True, capture_output=True,
    )
    return cert, key


@pytest.fixture(scope="module")
def two_host_servers(tls_files):
    cert, key = tls_files
    patch = pytest.MonkeyPatch()
    patch.setattr(config, "CREDENTIALED_ORIGINS", [FRONTEND])

    api = uvicorn.Server(uvicorn.Config(
        fastapi_app, host=API_IP, port=443, log_level="warning", ws="none",
        ssl_certfile=str(cert), ssl_keyfile=str(key),
    ))
    api_thread = threading.Thread(target=api.run, daemon=True)
    api_thread.start()

    class Handler(http.server.SimpleHTTPRequestHandler):
        def end_headers(self):
            self.send_header("X-Served-By", LOCAL_SERVER_HEADER)
            super().end_headers()

        def log_message(self, *args):
            pass

    httpd = http.server.ThreadingHTTPServer((FRONTEND_IP, 443), functools.partial(Handler, directory=str(FRONTEND_DIR)))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(str(cert), str(key))
    httpd.socket = context.wrap_socket(httpd.socket, server_side=True)
    web_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    web_thread.start()

    deadline = time.time() + 10
    while not api.started and time.time() < deadline:
        time.sleep(0.05)
    assert api.started
    yield
    api.should_exit = True
    httpd.shutdown()
    api_thread.join(timeout=5)
    web_thread.join(timeout=5)
    patch.undo()


@pytest.fixture(scope="module")
def browser(two_host_servers):
    if not Path(CHROMIUM_EXECUTABLE_PATH).exists():
        pytest.skip(f"no Chromium binary at {CHROMIUM_EXECUTABLE_PATH}")
    with sync_playwright() as p:
        b = p.chromium.launch(executable_path=CHROMIUM_EXECUTABLE_PATH, args=[
            "--no-sandbox",
            "--no-proxy-server",
            f"--host-resolver-rules=MAP jantarai.com {FRONTEND_IP},MAP api.jantarai.com {API_IP},"
            "MAP * ~NOTFOUND",
        ])
        yield b
        b.close()


@pytest.fixture()
def context(browser):
    ctx = browser.new_context(ignore_https_errors=True)
    ctx.route("https://cdn.paddle.com/**", lambda route: route.abort())
    yield ctx
    ctx.close()


@pytest.fixture()
def owner(second_restaurant):
    db = SessionLocal()
    email = unique_email()
    user_id = create_password_user(db, email, PASSWORD, restaurant_roles=[(second_restaurant, "owner")])
    db.close()
    return {"email": email, "id": user_id, "restaurant_id": second_restaurant}


def _sign_in(page, owner):
    response = page.goto(f"{FRONTEND}/login.html")
    assert response.headers.get("x-served-by") == LOCAL_SERVER_HEADER  # served locally, not the real site
    page.fill("#email", owner["email"])
    page.fill("#password", PASSWORD)
    with page.expect_response(f"{API}/auth/login") as login_info:
        page.click("#login-btn")
    assert login_info.value.status == 200
    from phase1_support import MFA_STATE, mfa_code_for
    if owner["email"] in MFA_STATE:
        # Receptionist Task 19: platform admins finish MFA on the real page,
        # with a genuine code (tests/phase1_support.py keeps their secret).
        page.wait_for_selector("#mfa-verify-form", state="visible")
        answer = mfa_code_for(owner["email"])
        if "recovery_code" in answer:
            page.click("#mfa-use-recovery")
            page.fill("#mfa-recovery", answer["recovery_code"])
        else:
            page.fill("#mfa-code", answer["code"])
        with page.expect_response(f"{API}/auth/mfa/verify") as verify_info:
            page.click("#mfa-verify-btn")
        assert verify_info.value.status == 200, verify_info.value.text()
    page.wait_for_url(f"{FRONTEND}/admin.html")
    page.wait_for_selector("#app-view", state="visible")
    # Test-side inspection of the browser's cookie jar (not page JS).
    return {c["name"]: c for c in page.context.cookies()}["__Host-csrf_token"]["value"]


def _login_via_fetch(page, owner):
    """The same cross-host request login.html makes, issued from a page on
    https://jantarai.com, returning the parsed JSON body."""
    return page.evaluate(
        """async ([api, email, password]) => {
            const r = await fetch(api + "/auth/login", {method: "POST", credentials: "include",
                headers: {"Content-Type": "application/json"}, body: JSON.stringify({email, password})});
            return {status: r.status, body: await r.json(),
                    cacheControl: r.headers.get("cache-control"), pragma: r.headers.get("pragma")};
        }""",
        [API, owner["email"], PASSWORD],
    )


def _fetch_status(page, method, path, headers=None):
    return page.evaluate(
        """async ([url, method, headers]) => (await fetch(url, {
            method, credentials: "include",
            headers: Object.assign({"Content-Type": "application/json"}, headers || {}),
            body: method === "GET" ? undefined : JSON.stringify({phone: "0300 000 0000"}),
        })).status""",
        [API + path, method, headers or {}],
    )


def test_login_returns_csrf_token_in_json_and_page_cannot_read_cookie(context, owner):
    page = context.new_page()
    response = page.goto(f"{FRONTEND}/login.html")
    assert response.headers.get("x-served-by") == LOCAL_SERVER_HEADER
    result = _login_via_fetch(page, owner)
    assert result["status"] == 200
    token = result["body"]["csrf_token"]
    assert token
    cookies = {c["name"]: c for c in context.cookies()}
    assert cookies["__Host-csrf_token"]["value"] == token
    # The session credential never appears in any JSON body.
    session_secret = cookies["__Host-session"]["value"]
    assert session_secret.split(".", 1)[1] not in str(result["body"])
    assert session_secret.split(".", 1)[0] not in str(result["body"])
    assert page.evaluate("document.cookie") == ""

    # B1: the token-bearing responses forbid caching, on real TLS responses.
    assert (result["cacheControl"], result["pragma"]) == ("no-store", "no-cache")
    csrf = page.evaluate(
        """async (api) => { const r = await fetch(api + "/auth/csrf", {credentials: "include"});
            return [r.status, r.headers.get("cache-control"), r.headers.get("pragma")]; }""",
        API,
    )
    assert csrf == [200, "no-store", "no-cache"]


def test_cross_host_cookies_csrf_and_logout(context, owner):
    page = context.new_page()
    login_body = {"csrf_token": _sign_in(page, owner)}

    # Both cookies belong to the API host only (host-only, no Domain).
    cookies = {c["name"]: c for c in context.cookies()}
    session_cookie, csrf_cookie = cookies["__Host-session"], cookies["__Host-csrf_token"]
    for cookie in (session_cookie, csrf_cookie):
        assert cookie["domain"] == "api.jantarai.com"   # not ".jantarai.com"
        assert cookie["secure"] is True
        assert cookie["sameSite"] == "Lax"
        assert cookie["path"] == "/"
    assert session_cookie["httpOnly"] is True
    assert csrf_cookie["httpOnly"] is False
    assert csrf_cookie["value"] == login_body["csrf_token"]

    # The frontend host CANNOT read either API-host cookie.
    assert page.evaluate("document.cookie") == ""
    # The token is held only in page memory — not persisted anywhere.
    assert page.evaluate("window.JantarApi.getCsrf()") == login_body["csrf_token"]
    storage = page.evaluate("JSON.stringify([Object.entries(localStorage), Object.entries(sessionStorage)])")
    assert login_body["csrf_token"] not in storage
    assert session_cookie["value"] not in storage

    # A cookie-authenticated write with the returned token succeeds...
    path = f"/admin/restaurant/{owner['restaurant_id']}"
    status = page.evaluate(
        "async ([p]) => (await api(p, {method: 'PATCH', body: JSON.stringify({phone: '0300 111 2222'})})).status",
        [path],
    )
    assert status == 200
    # ...while a missing or incorrect token is refused.
    assert _fetch_status(page, "PATCH", path) == 403
    assert _fetch_status(page, "PATCH", path, {"X-CSRF-Token": "not-the-token"}) == 403
    # Reads need no token (cookie travels same-site with credentials).
    assert _fetch_status(page, "GET", "/admin/me") == 200

    # Logout revokes the session server-side and clears the API cookies.
    page.click("#logout-btn")
    page.wait_for_selector("#login-view", state="visible")
    deadline = time.time() + 5
    while time.time() < deadline:
        db = SessionLocal()
        sessions = db.query(models.AdminSession).filter_by(admin_user_id=owner["id"]).all()
        db.close()
        if sessions and all(s.revoked_at is not None for s in sessions):
            break
        time.sleep(0.1)
    assert sessions and all(s.revoked_at is not None for s in sessions)
    assert _fetch_status(page, "GET", "/admin/me") == 401
    assert "__Host-session" not in {c["name"] for c in context.cookies()}


def test_reloaded_dashboard_refetches_token_and_survives_rotation(context, owner):
    page = context.new_page()
    first_token = _sign_in(page, owner)

    # A reload loses page memory; the dashboard re-fetches the token from
    # GET /auth/csrf (it never tries the cookie jar).
    page.reload()
    page.wait_for_selector("#app-view", state="visible")
    assert page.evaluate("window.JantarApi.getCsrf()") == first_token

    # The owner signs in again in another tab: the CSRF cookie rotates and
    # this page's in-memory copy goes stale.
    other = context.new_page()
    other.goto(f"{FRONTEND}/login.html")
    rotated = other.evaluate(
        """async ([api, email, password]) => (await (await fetch(api + "/auth/login", {
            method: "POST", credentials: "include", headers: {"Content-Type": "application/json"},
            body: JSON.stringify({email, password})})).json()).csrf_token""",
        [API, owner["email"], PASSWORD],
    )
    assert rotated and rotated != first_token
    path = f"/admin/restaurant/{owner['restaurant_id']}"
    # The stale token alone is refused...
    assert _fetch_status(page, "PATCH", path, {"X-CSRF-Token": first_token}) == 403
    # ...but the dashboard's api() re-fetches the current token and succeeds.
    status = page.evaluate(
        "async ([p]) => (await api(p, {method: 'PATCH', body: JSON.stringify({phone: '0300 333 4444'})})).status",
        [path],
    )
    assert status == 200
    assert page.evaluate("window.JantarApi.getCsrf()") == rotated
    assert page.evaluate("document.cookie") == ""


# --- Receptionist Task 19: platform-admin MFA through the real pages ----------------------

def _platform_admin(enrolled):
    db = SessionLocal()
    email = unique_email("browser-super")
    user_id = create_password_user(db, email, PASSWORD, platform_role="super_admin", mfa_enrolled=enrolled)
    db.close()
    return {"email": email, "id": user_id}


def _password_step(page, admin):
    page.goto(f"{FRONTEND}/login.html")
    page.fill("#email", admin["email"])
    page.fill("#password", PASSWORD)
    with page.expect_response(f"{API}/auth/login") as login_info:
        page.click("#login-btn")
    assert login_info.value.status == 200


def test_platform_admin_enrolls_mfa_on_the_login_page_then_reaches_the_dashboard(context):
    from app import mfa
    admin = _platform_admin(enrolled=False)
    page = context.new_page()
    _password_step(page, admin)
    page.wait_for_selector("#mfa-enroll-form", state="visible")
    assert page.is_hidden("#login-form")
    # Before MFA, the browser's session has no platform access at all.
    assert _fetch_status(page, "GET", "/admin/platform/restaurants") == 403
    page.wait_for_function("() => document.getElementById('mfa-secret').value.length >= 32")
    secret = page.input_value("#mfa-secret")
    assert page.get_attribute("#mfa-otpauth", "href").startswith("otpauth://totp/")
    page.fill("#mfa-enroll-code", "000000")
    page.click("#mfa-enroll-btn")
    page.wait_for_function("() => document.getElementById('mfa-enroll-status').textContent.length > 0")
    page.fill("#mfa-enroll-code", mfa.totp_at(secret, mfa.current_step()))
    with page.expect_response(f"{API}/auth/mfa/enroll/confirm") as confirm:
        page.click("#mfa-enroll-btn")
    assert confirm.value.status == 200
    page.wait_for_selector("#mfa-codes", state="visible")
    assert page.locator("#mfa-codes-list li").count() == mfa.RECOVERY_CODE_COUNT
    assert page.is_disabled("#mfa-codes-done")
    assert page.input_value("#mfa-secret") == ""                   # secret cleared from the page
    page.check("#mfa-codes-saved")
    page.click("#mfa-codes-done")
    page.wait_for_url(f"{FRONTEND}/admin.html")
    page.wait_for_selector("#app-view", state="visible")
    assert _fetch_status(page, "GET", "/admin/platform/restaurants") == 200


def test_unfinished_mfa_on_the_dashboard_is_sent_back_to_the_code_step(context):
    from phase1_support import mfa_code_for
    admin = _platform_admin(enrolled=True)
    page = context.new_page()
    _password_step(page, admin)
    page.wait_for_selector("#mfa-verify-form", state="visible")
    page.goto(f"{FRONTEND}/admin.html")                           # skip the code step
    page.wait_for_url(f"{FRONTEND}/login.html?mfa=1")
    page.wait_for_selector("#mfa-verify-form", state="visible")
    page.fill("#mfa-code", mfa_code_for(admin["email"])["code"])
    with page.expect_response(f"{API}/auth/mfa/verify") as verify:
        page.click("#mfa-verify-btn")
    assert verify.value.status == 200
    page.wait_for_url(f"{FRONTEND}/admin.html")
    page.wait_for_selector("#app-view", state="visible")
