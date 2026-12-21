"""
Real-browser tests for frontend/js/jantar-env.js (staging configuration).

Pages are loaded under their REAL hostnames — https://jantarai.com,
https://www.jantarai.com, https://staging.jantarai.com and a Vercel-style
preview host — without DNS or the internet: Playwright intercepts every
request. Frontend files are served from the repository's frontend/ dir,
Paddle.js is replaced by a recording stub, the configured API hosts get
mock JSON answers (with CORS headers, so the browser's own CORS checks
still run), and EVERY request is recorded. Anything else is aborted.

Proves:
  - staging pages talk only to https://api-staging.jantarai.com, never to
    a production API, and page variables cannot redirect them;
  - production endpoints are unchanged;
  - an unknown host (e.g. a Vercel preview) sends nothing to any API and
    never initialises Paddle;
  - Paddle sandbox and production stay isolated (token prefix, declared
    environment, page environment and backend environment must agree).
"""

import json
import os
from pathlib import Path
from urllib.parse import urlparse

import pytest

playwright_sync_api = pytest.importorskip("playwright.sync_api")
sync_playwright = playwright_sync_api.sync_playwright

CHROMIUM_EXECUTABLE_PATH = os.environ.get(
    "CHROMIUM_EXECUTABLE_PATH", "/opt/pw-browsers/chromium-1194/chrome-linux/chrome"
)
FRONTEND_DIR = Path(__file__).resolve().parent.parent.parent / "frontend"

PRODUCTION_SITE = "https://jantarai.com"
STAGING_SITE = "https://staging.jantarai.com"
PREVIEW_SITE = "https://restaurant-ai-agent-git-preview-example.vercel.app"
# Hosts that are not a Jantar environment: a Vercel preview, Vercel's own
# production alias for the project, and an unrelated domain.
UNKNOWN_SITES = (PREVIEW_SITE, "https://restaurant-ai-agent.vercel.app", "https://unrelated-host.example")
SITE_HOSTS = {"jantarai.com", "www.jantarai.com", "staging.jantarai.com"} | {urlparse(s).hostname for s in UNKNOWN_SITES}
API_PAGES = ("admin.html", "signup.html", "login.html", "activate.html", "verify-email.html",
             "reset-password.html", "plan-confirmation.html", "pricing.html", "demo.html")
STAGING_API_HOST = "api-staging.jantarai.com"
PRODUCTION_API_HOSTS = {"api.jantarai.com", "restaurant-ai-agent-production-834f.up.railway.app"}
LIVE_IDS = {
    "starter": "pri_01m2gvtqa1h6ecyq45nt61wkk8",
    "growth": "pri_01m2gw4307t3zt670b86mfzs5d",
    "pro": "pri_01m2gw98h023yskcr1cfw3qhw6",
}
SANDBOX_IDS = {plan: "pri_" + ("sbx" + plan).ljust(26, "0") for plan in LIVE_IDS}

PADDLE_STUB_JS = """
window.__paddle = { env: [], init: [], open: [] };
window.Paddle = {
  Environment: { set: function (e) { window.__paddle.env.push(e); } },
  Initialize: function (o) { window.__paddle.init.push(o.token); },
  Checkout: { open: function (o) { window.__paddle.open.push(o); } }
};
"""

CONTENT_TYPES = {".html": "text/html", ".js": "application/javascript", ".css": "text/css",
                 ".svg": "image/svg+xml", ".png": "image/png", ".xml": "application/xml", ".txt": "text/plain"}


def paddle_config(token, environment, price_ids):
    return (f"window.PADDLE_CLIENT_TOKEN = {json.dumps(token)};"
            f"window.PADDLE_ENVIRONMENT = {json.dumps(environment)};"
            f"window.PADDLE_PRICE_IDS = {json.dumps(price_ids)};")


PRODUCTION_CONFIG = paddle_config("live_exampletoken", "production", LIVE_IDS)
SANDBOX_CONFIG = paddle_config("test_exampletoken", "sandbox", SANDBOX_IDS)


class FakeInternet:
    def __init__(self, config_js=PRODUCTION_CONFIG, api=None):
        self.config_js = config_js
        self.api = api or {}
        self.requests = []

    def api_hosts_contacted(self):
        return {urlparse(u).hostname for _, u in self.requests
                if urlparse(u).hostname not in SITE_HOSTS | {"cdn.paddle.com"}}

    def handle(self, route, request):
        url = urlparse(request.url)
        self.requests.append((request.method, request.url))
        host = url.hostname
        if host == "cdn.paddle.com":
            return route.fulfill(status=200, content_type="application/javascript", body=PADDLE_STUB_JS)
        if host in SITE_HOSTS:
            if url.path == "/api/paddle-config.js":
                return route.fulfill(status=200, content_type="application/javascript", body=self.config_js)
            path = (FRONTEND_DIR / url.path.lstrip("/")).resolve()
            if FRONTEND_DIR.resolve() in path.parents and path.is_file():
                return route.fulfill(status=200, body=path.read_bytes(),
                                     content_type=CONTENT_TYPES.get(path.suffix, "application/octet-stream"))
            return route.fulfill(status=404, body="not found")
        if host == STAGING_API_HOST or host in PRODUCTION_API_HOSTS:
            origin = request.headers.get("origin", "")
            cors = {"Access-Control-Allow-Origin": origin, "Access-Control-Allow-Credentials": "true",
                    "Access-Control-Allow-Headers": "content-type, x-csrf-token, x-admin-api-key",
                    "Access-Control-Allow-Methods": "GET, POST, OPTIONS", "Vary": "Origin"}
            if request.method == "OPTIONS":
                return route.fulfill(status=204, headers=cors, body="")
            status, body = self.api.get((request.method, url.path), (401, {"detail": "Not authenticated"}))
            return route.fulfill(status=status, headers=cors, content_type="application/json", body=json.dumps(body))
        return route.abort()


@pytest.fixture(scope="module")
def browser():
    if not Path(CHROMIUM_EXECUTABLE_PATH).exists():
        pytest.skip(f"no Chromium binary at {CHROMIUM_EXECUTABLE_PATH}")
    with sync_playwright() as p:
        # No proxy and no DNS at all: every response comes from FakeInternet,
        # so not even a speculative preconnect can reach a real host.
        b = p.chromium.launch(executable_path=CHROMIUM_EXECUTABLE_PATH, args=[
            "--no-sandbox", "--no-proxy-server", "--host-resolver-rules=MAP * ~NOTFOUND"])
        yield b
        b.close()


@pytest.fixture()
def open_page(browser):
    contexts = []

    def _open(url, net, init_script=None):
        ctx = browser.new_context()
        contexts.append(ctx)
        ctx.route("**/*", net.handle)
        if init_script:
            ctx.add_init_script(init_script)
        page = ctx.new_page()
        page.goto(url)
        return page

    yield _open
    for ctx in contexts:
        ctx.close()


def _env(page):
    return page.evaluate("({name: JantarEnv.name, apiBase: JantarEnv.apiBase, directApiBase: JantarEnv.directApiBase,"
                         " siteOrigin: JantarEnv.siteOrigin, paddleEnvironment: JantarEnv.paddleEnvironment})")


SIGNUP_API = {("GET", "/signup/config"): (200, {"turnstile_site_key": None}),
              ("POST", "/signup/restaurants"): (202, {"message": "Check your inbox."})}


def _submit_signup(page):
    page.fill("#restaurant-name", "Env Bistro")
    page.fill("#owner-email", "owner@example.test")
    page.click("#submit-btn")


# --- API hosts ---

def test_production_endpoints_are_unchanged(open_page):
    for site in (PRODUCTION_SITE, "https://www.jantarai.com"):
        net = FakeInternet(api=SIGNUP_API)
        page = open_page(f"{site}/signup.html", net)
        assert _env(page) == {
            "name": "production", "apiBase": "https://api.jantarai.com",
            "directApiBase": "https://restaurant-ai-agent-production-834f.up.railway.app",
            "siteOrigin": "https://jantarai.com", "paddleEnvironment": "production",
        }
        _submit_signup(page)
        page.wait_for_selector("#sent-view", state="visible")
        assert ("POST", "https://api.jantarai.com/signup/restaurants") in net.requests


def test_staging_signup_and_login_reach_only_the_staging_api(open_page):
    api = {**SIGNUP_API, ("POST", "/auth/login"): (401, {"detail": "Incorrect email or password."})}
    net = FakeInternet(config_js=SANDBOX_CONFIG, api=api)
    page = open_page(f"{STAGING_SITE}/signup.html", net)
    assert _env(page) == {
        "name": "staging", "apiBase": "https://api-staging.jantarai.com",
        "directApiBase": "https://api-staging.jantarai.com",
        "siteOrigin": "https://staging.jantarai.com", "paddleEnvironment": "sandbox",
    }
    _submit_signup(page)
    page.wait_for_selector("#sent-view", state="visible")

    page.goto(f"{STAGING_SITE}/login.html")
    page.fill("#email", "owner@example.test")
    page.fill("#password", "a long enough password")
    page.click("#login-btn")
    page.wait_for_function("document.getElementById('login-status').textContent.length > 0")

    assert ("POST", "https://api-staging.jantarai.com/signup/restaurants") in net.requests
    assert ("POST", "https://api-staging.jantarai.com/auth/login") in net.requests
    assert net.api_hosts_contacted() == {STAGING_API_HOST}


def test_page_variables_cannot_redirect_staging_to_production(open_page):
    override = ("window.JANTAR_API_BASE = 'https://api.jantarai.com';"
                "window.JANTAR_DIRECT_API_BASE = 'https://restaurant-ai-agent-production-834f.up.railway.app';"
                "window.JANTAR_PADDLE_ENVIRONMENT = 'production';")
    net = FakeInternet(config_js=SANDBOX_CONFIG, api=SIGNUP_API)
    page = open_page(f"{STAGING_SITE}/signup.html", net, init_script=override)
    assert _env(page)["apiBase"] == "https://api-staging.jantarai.com"
    assert _env(page)["paddleEnvironment"] == "sandbox"
    _submit_signup(page)
    page.wait_for_selector("#sent-view", state="visible")
    assert net.api_hosts_contacted() == {STAGING_API_HOST}


def test_staging_dashboard_and_demo_reach_only_the_staging_api(open_page):
    net = FakeInternet(config_js=SANDBOX_CONFIG, api={("POST", "/chat"): (200, {"reply": "Hello from staging"})})
    page = open_page(f"{STAGING_SITE}/admin.html", net)
    assert page.evaluate("API_BASE") == "https://api-staging.jantarai.com"
    result = page.evaluate("trySignIn('staging-test-key')")
    assert result["ok"] is False
    assert ("GET", "https://api-staging.jantarai.com/admin/me") in net.requests

    page.goto(f"{STAGING_SITE}/demo.html")
    page.fill("#user-input", "Hi")
    page.click("#send-btn")
    page.wait_for_selector("text=Hello from staging")
    assert ("POST", "https://api-staging.jantarai.com/chat") in net.requests
    assert net.api_hosts_contacted() == {STAGING_API_HOST}


def test_unknown_host_sends_nothing_to_any_api(open_page):
    net = FakeInternet(config_js=PRODUCTION_CONFIG, api=SIGNUP_API)
    page = open_page(f"{PREVIEW_SITE}/signup.html", net)
    assert _env(page)["name"] == "unconfigured"
    assert _env(page)["apiBase"] is None and _env(page)["directApiBase"] is None
    _submit_signup(page)
    page.wait_for_function("document.querySelector('.status.visible') !== null")
    assert "not connected" in page.inner_text("body")

    page.goto(f"{PREVIEW_SITE}/admin.html")
    assert page.evaluate("API_BASE") is None
    assert page.evaluate("trySignIn('k')")["ok"] is False
    page.goto(f"{PREVIEW_SITE}/demo.html")
    page.fill("#user-input", "Hi")
    page.click("#send-btn")
    page.wait_for_selector("text=Sorry, something went wrong")

    assert net.api_hosts_contacted() == set()


@pytest.mark.parametrize("site", UNKNOWN_SITES)
def test_unknown_hosts_send_no_null_path_or_api_requests(open_page, site):
    """Regression: on an unknown host the dashboard's session resume used
    to request "<page host>/null/admin/me" (a null API base). No page may
    request a /null/ path or contact any API host — production included."""
    net = FakeInternet(config_js=PRODUCTION_CONFIG, api=SIGNUP_API)
    page = None
    for name in API_PAGES:
        if page is None:
            page = open_page(f"{site}/{name}", net)
        else:
            page.goto(f"{site}/{name}")
        page.wait_for_load_state("networkidle")
        assert page.evaluate("JantarEnv.name") == "unconfigured", name
    # Run the dashboard's session-resume step explicitly as well.
    page.goto(f"{site}/admin.html")
    page.evaluate("tryResumeSession()")
    page.wait_for_load_state("networkidle")

    null_requests = [u for _, u in net.requests if "/null/" in urlparse(u).path or "/null" == urlparse(u).path[:5]]
    assert null_requests == []
    assert net.api_hosts_contacted() == set()
    assert not {urlparse(u).hostname for _, u in net.requests} & PRODUCTION_API_HOSTS


# --- Paddle isolation ---

def _pricing(open_page, site, config_js):
    net = FakeInternet(config_js=config_js)
    page = open_page(f"{site}/pricing.html", net)
    return page, page.evaluate("window.__paddle")


def test_production_pricing_checkout_is_unchanged(open_page):
    page, paddle = _pricing(open_page, PRODUCTION_SITE, PRODUCTION_CONFIG)
    assert paddle["env"] == [] and paddle["init"] == ["live_exampletoken"]
    page.click("button[data-plan='growth']")
    opened = page.evaluate("window.__paddle.open")
    assert opened[0]["items"] == [{"priceId": LIVE_IDS["growth"], "quantity": 1}]
    assert opened[0]["settings"]["successUrl"] == "https://jantarai.com/checkout-success.html"


def test_staging_pricing_uses_the_sandbox(open_page):
    page, paddle = _pricing(open_page, STAGING_SITE, SANDBOX_CONFIG)
    assert paddle["env"] == ["sandbox"] and paddle["init"] == ["test_exampletoken"]
    page.click("button[data-plan='pro']")
    opened = page.evaluate("window.__paddle.open")
    assert opened[0]["items"] == [{"priceId": SANDBOX_IDS["pro"], "quantity": 1}]
    assert opened[0]["settings"]["successUrl"] == "https://staging.jantarai.com/checkout-success.html"


@pytest.mark.parametrize("site, config_js", [
    (STAGING_SITE, PRODUCTION_CONFIG),                                          # live config on staging
    (PRODUCTION_SITE, SANDBOX_CONFIG),                                          # sandbox config on production
    (STAGING_SITE, paddle_config("live_exampletoken", "sandbox", SANDBOX_IDS)),  # live token declared sandbox
    (PRODUCTION_SITE, paddle_config("test_exampletoken", "production", LIVE_IDS)),  # sandbox token declared live
    (PRODUCTION_SITE, paddle_config("live_exampletoken", "invalid", None)),     # invalid environment
    (PREVIEW_SITE, PRODUCTION_CONFIG),                                          # unknown host
])
def test_mismatched_paddle_configuration_never_initialises_or_opens_checkout(open_page, site, config_js):
    page, paddle = _pricing(open_page, site, config_js)
    assert paddle["init"] == [] and paddle["env"] == []
    page.click("button[data-plan='growth']")
    assert page.is_visible("#checkout-error")
    assert page.evaluate("window.__paddle.open") == []


def test_missing_price_ids_disable_checkout(open_page):
    page, paddle = _pricing(open_page, STAGING_SITE, paddle_config("", "sandbox", None))
    page.click("button[data-plan='growth']")
    assert page.is_visible("#checkout-error")
    assert page.evaluate("window.__paddle.open") == []


SIGNUP_STATE = {
    "restaurant_id": 41, "restaurant_name": "Env Bistro", "continuation_token": "c" * 43,
    "checkout_reference": "r" * 43, "selected_plan_code": "growth",
    "plans": [{"plan_code": "growth", "display_name": "Growth", "monthly_price_usd": 79}],
}


def _plan_confirmation(open_page, backend_environment, price_id):
    api = {("POST", "/signup/41/start-checkout"): (200, {
        "checkout_token": "t" * 40, "price_id": price_id, "plan_code": "growth",
        "customer_email": "owner@example.test", "paddle_environment": backend_environment})}
    net = FakeInternet(config_js=SANDBOX_CONFIG, api=api)
    init = ("if (location.hostname === 'staging.jantarai.com') "
            f"sessionStorage.setItem('jantar_signup', {json.dumps(json.dumps(SIGNUP_STATE))});")
    page = open_page(f"{STAGING_SITE}/plan-confirmation.html", net, init_script=init)
    page.click("#checkout-btn")
    page.wait_for_function("document.getElementById('checkout-btn').textContent.indexOf('Preparing') === -1")
    return page, net


def test_signup_checkout_refuses_a_backend_in_the_other_paddle_environment(open_page):
    page, net = _plan_confirmation(open_page, "production", LIVE_IDS["growth"])
    assert page.evaluate("window.__paddle.open") == []
    # (This mock backend ignores the page's paddle_environment, like an older
    # backend would, so the page's own post-response check must catch it.)
    assert "payment settings don't match" in page.inner_text("#checkout-status")
    assert net.api_hosts_contacted() == {STAGING_API_HOST}


def test_signup_checkout_opens_when_environments_match(open_page):
    page, _ = _plan_confirmation(open_page, "sandbox", SANDBOX_IDS["growth"])
    opened = page.evaluate("window.__paddle.open")
    assert opened[0]["items"] == [{"priceId": SANDBOX_IDS["growth"], "quantity": 1}]
    assert page.evaluate("window.__paddle.env") == ["sandbox"]


def _dashboard_checkout(open_page, backend_environment, price_ids):
    api = {("POST", "/admin/restaurant/7/checkout-session"): (200, {
        "checkout_token": "t" * 40, "price_ids": price_ids, "paddle_environment": backend_environment})}
    net = FakeInternet(config_js=SANDBOX_CONFIG, api=api)
    page = open_page(f"{STAGING_SITE}/admin.html", net)
    page.evaluate("""() => {
        currentRestaurantId = 7;
        api = (path, opts) => fetch(API_BASE + path, Object.assign({}, opts, {headers: {'X-Admin-API-Key': 'k'}}));
        const el = document.createElement('div'); el.id = 'subscription-checkout-error'; document.body.appendChild(el);
    }""")
    page.evaluate("startAdminPaddleCheckout('pro')")
    return page, net


def test_dashboard_checkout_refuses_a_backend_in_the_other_paddle_environment(open_page):
    page, net = _dashboard_checkout(open_page, "production", LIVE_IDS)
    assert page.evaluate("window.__paddle.open") == []
    assert "visible" in page.get_attribute("#subscription-checkout-error", "class")
    assert net.api_hosts_contacted() == {STAGING_API_HOST}


def test_dashboard_checkout_uses_the_backends_sandbox_price(open_page):
    page, _ = _dashboard_checkout(open_page, "sandbox", SANDBOX_IDS)
    opened = page.evaluate("window.__paddle.open")
    assert opened[0]["items"] == [{"priceId": SANDBOX_IDS["pro"], "quantity": 1}]
