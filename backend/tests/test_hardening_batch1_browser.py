"""
Hardening Batch 1 — real-browser regression tests (S1, S2).

S1  plan-confirmation sends its own Paddle environment with start-checkout;
    a configuration mismatch on the page sends nothing, and a backend
    refusal (409 checkout_environment_mismatch) never opens a checkout.
S2  Every checkout failure shows its real cause. Only a genuinely missing
    paddle.js mentions ad-blockers; missing configuration, environment
    mismatch and token mismatch each get their own message.

Uses the fully intercepted, DNS-less browser from
tests/test_staging_configuration_browser.py (no real network).
"""

import json

import pytest

import test_staging_configuration_browser as base

browser = base.browser          # re-exported pytest fixtures
open_page = base.open_page

STAGING, PRODUCTION = base.STAGING_SITE, base.PRODUCTION_SITE
SANDBOX_CONFIG, PRODUCTION_CONFIG = base.SANDBOX_CONFIG, base.PRODUCTION_CONFIG
config_js = base.paddle_config

MSG_NOT_LOADED = "ad-blocker"
MSG_SETUP = "isn't set up on this site"
MSG_ENVIRONMENT = "payment settings don't match"
MSG_TOKEN = "payment key doesn't match"


class Net(base.FakeInternet):
    """FakeInternet that also records request bodies and can block Paddle.js
    like an ad-blocker would."""

    def __init__(self, *args, block_paddle=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.block_paddle = block_paddle
        self.bodies = []

    def handle(self, route, request):
        if self.block_paddle and "cdn.paddle.com" in request.url:
            self.requests.append((request.method, request.url))
            return route.abort()
        if request.method == "POST" and request.post_data:
            self.bodies.append((request.url, json.loads(request.post_data)))
        return super().handle(route, request)

    def posts_to(self, suffix):
        return [b for u, b in self.bodies if u.endswith(suffix)]


def _signup_state_init(host):
    return (f"if (location.hostname === {json.dumps(host)}) "
            f"sessionStorage.setItem('jantar_signup', {json.dumps(json.dumps(base.SIGNUP_STATE))});")


def _plan_confirmation(open_page, site, net):
    host = site.split("//", 1)[1]
    page = open_page(f"{site}/plan-confirmation.html", net, init_script=_signup_state_init(host))
    page.click("#checkout-btn")
    page.wait_for_function("document.getElementById('checkout-btn').textContent.indexOf('Preparing') === -1")
    page.wait_for_timeout(100)
    return page


def _start_response(environment, price_id, status=200):
    if status != 200:
        return (status, {"detail": "checkout_environment_mismatch"})
    return (200, {"checkout_token": "t" * 40, "price_id": price_id, "plan_code": "growth",
                  "customer_email": "owner@example.test", "paddle_environment": environment})


START = ("POST", "/signup/41/start-checkout")


# --- S1: ordering and environment hand-off ---

def test_staging_signup_checkout_sends_sandbox_and_opens(open_page):
    net = Net(config_js=SANDBOX_CONFIG, api={START: _start_response("sandbox", base.SANDBOX_IDS["growth"])})
    page = _plan_confirmation(open_page, STAGING, net)
    assert net.posts_to("/start-checkout")[0]["paddle_environment"] == "sandbox"
    opened = page.evaluate("window.__paddle.open")
    assert opened[0]["items"] == [{"priceId": base.SANDBOX_IDS["growth"], "quantity": 1}]


def test_production_signup_checkout_sends_production_and_opens(open_page):
    net = Net(config_js=PRODUCTION_CONFIG, api={START: _start_response("production", base.LIVE_IDS["growth"])})
    page = _plan_confirmation(open_page, PRODUCTION, net)
    assert net.posts_to("/start-checkout")[0]["paddle_environment"] == "production"
    assert ("POST", "https://api.jantarai.com/signup/41/start-checkout") in net.requests
    opened = page.evaluate("window.__paddle.open")
    assert opened[0]["items"] == [{"priceId": base.LIVE_IDS["growth"], "quantity": 1}]
    assert page.evaluate("window.__paddle.env") == []


def test_backend_refusal_shows_environment_message_and_never_opens(open_page):
    net = Net(config_js=SANDBOX_CONFIG, api={START: _start_response(None, None, status=409)})
    page = _plan_confirmation(open_page, STAGING, net)
    assert len(net.posts_to("/start-checkout")) == 1
    assert page.evaluate("window.__paddle.open") == []
    text = page.inner_text("#checkout-status")
    assert MSG_ENVIRONMENT in text and MSG_NOT_LOADED not in text


# --- S2: accurate messages (plan-confirmation) ---

@pytest.mark.parametrize("site, cfg, block, expected", [
    (STAGING, SANDBOX_CONFIG, True, MSG_NOT_LOADED),                                         # paddle.js blocked
    (STAGING, config_js("", "sandbox", base.SANDBOX_IDS), False, MSG_SETUP),                 # no token
    (STAGING, PRODUCTION_CONFIG, False, MSG_ENVIRONMENT),                                    # live config on staging
    (PRODUCTION, SANDBOX_CONFIG, False, MSG_ENVIRONMENT),                                    # sandbox config on production
    (STAGING, config_js("live_exampletoken", "sandbox", base.SANDBOX_IDS), False, MSG_TOKEN),  # token/env mismatch
    (PRODUCTION, config_js("test_exampletoken", "production", base.LIVE_IDS), False, MSG_TOKEN),
    (PRODUCTION, config_js("live_exampletoken", "invalid", None), False, MSG_ENVIRONMENT),
])
def test_plan_confirmation_names_the_real_cause_and_sends_nothing(open_page, site, cfg, block, expected):
    net = Net(config_js=cfg, block_paddle=block)
    page = _plan_confirmation(open_page, site, net)
    text = page.inner_text("#checkout-status")
    assert expected in text
    if expected != MSG_NOT_LOADED:
        assert MSG_NOT_LOADED not in text
    assert net.posts_to("/start-checkout") == []  # nothing recorded server-side, no token
    assert page.evaluate("window.__paddle ? window.__paddle.open : []") == []


# --- S2: accurate messages (pricing page) ---

@pytest.mark.parametrize("site, cfg, block, expected", [
    (PRODUCTION, PRODUCTION_CONFIG, True, MSG_NOT_LOADED),
    (STAGING, config_js("test_exampletoken", "sandbox", None), False, MSG_SETUP),  # no price ids
    (STAGING, config_js("", "sandbox", base.SANDBOX_IDS), False, MSG_SETUP),
    (STAGING, PRODUCTION_CONFIG, False, MSG_ENVIRONMENT),
    (STAGING, config_js("live_exampletoken", "sandbox", base.SANDBOX_IDS), False, MSG_TOKEN),
    (base.PREVIEW_SITE, PRODUCTION_CONFIG, False, MSG_SETUP),
])
def test_pricing_names_the_real_cause(open_page, site, cfg, block, expected):
    net = Net(config_js=cfg, block_paddle=block)
    page = open_page(f"{site}/pricing.html", net)
    page.click("button[data-plan='growth']")
    assert page.is_visible("#checkout-error")
    text = page.inner_text("#checkout-error")
    assert expected in text
    if expected != MSG_NOT_LOADED:
        assert MSG_NOT_LOADED not in text
    assert "Need help? Email us at" in text  # support contact kept


def test_pricing_success_path_unchanged(open_page):
    net = Net(config_js=PRODUCTION_CONFIG)
    page = open_page(f"{PRODUCTION}/pricing.html", net)
    page.click("button[data-plan='growth']")
    assert not page.is_visible("#checkout-error")
    assert page.evaluate("window.__paddle.open")[0]["items"] == [{"priceId": base.LIVE_IDS["growth"], "quantity": 1}]


# --- S2: accurate messages (dashboard) ---

def _dashboard(open_page, net):
    page = open_page(f"{STAGING}/admin.html", net)
    page.evaluate("""() => {
        currentRestaurantId = 7;
        api = (path, opts) => fetch(API_BASE + path, Object.assign({}, opts, {headers: {'X-Admin-API-Key': 'k'}}));
        const p = document.createElement('p'); p.id = 'subscription-checkout-error';
        const s = document.createElement('span'); s.id = 'subscription-checkout-error-message';
        p.appendChild(s); document.body.appendChild(p);
    }""")
    page.evaluate("startAdminPaddleCheckout('pro')")
    return page.inner_text("#subscription-checkout-error-message")


SESSION = ("POST", "/admin/restaurant/7/checkout-session")


@pytest.mark.parametrize("cfg, block, backend, expected", [
    (SANDBOX_CONFIG, True, ("sandbox", base.SANDBOX_IDS), MSG_NOT_LOADED),
    (PRODUCTION_CONFIG, False, ("sandbox", base.SANDBOX_IDS), MSG_ENVIRONMENT),   # page config wrong
    (SANDBOX_CONFIG, False, ("production", base.LIVE_IDS), MSG_ENVIRONMENT),      # backend in other env
    (SANDBOX_CONFIG, False, ("sandbox", {}), MSG_SETUP),                         # backend has no price ids
])
def test_dashboard_names_the_real_cause(open_page, cfg, block, backend, expected):
    environment, ids = backend
    net = Net(config_js=cfg, block_paddle=block,
              api={SESSION: (200, {"checkout_token": "t" * 40, "price_ids": ids, "paddle_environment": environment})})
    text = _dashboard(open_page, net)
    assert expected in text
    if expected != MSG_NOT_LOADED:
        assert MSG_NOT_LOADED not in text
