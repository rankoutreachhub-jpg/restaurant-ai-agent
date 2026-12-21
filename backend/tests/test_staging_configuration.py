"""
Staging configuration (backend + Vercel runtime config + client IP).

  - Paddle environment and price ids come from configuration; production
    defaults are exactly the live ids; sandbox requires its own ids and
    refuses live ones; any invalid configuration stops the server.
  - A sandbox backend never maps a live price id to a plan, and reports
    its Paddle environment to the checkout pages.
  - frontend/api/paddle-config.js (executed with Node) emits the same
    rules to the browser.
  - Client IP headers that no trusted proxy wrote (X-Real-IP & co.) are
    never used, so they cannot pick a rate-limit key.

No real Paddle request or payment and no real email happens here.
"""

import json
import os
import shutil
import subprocess
import sys
import textwrap
from contextlib import contextmanager
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

from app import config, models, paddle_webhooks
from app.client_ip import client_ip
from app.main import app
from app.routers import signup as signup_router
from phase1_support import (
    FakeResend, configure_email, post_paddle, signup, start_checkout, subscription_created, unique_email, verify,
)

BACKEND_DIR = Path(__file__).resolve().parent.parent
PADDLE_CONFIG_JS = BACKEND_DIR.parent / "frontend" / "api" / "paddle-config.js"
LIVE = dict(config.LIVE_PADDLE_PRICE_IDS)
SANDBOX = {plan: "pri_" + ("sbx" + plan).ljust(26, "0") for plan in LIVE}
SANDBOX_ENV = {f"PADDLE_PRICE_ID_{plan.upper()}": price for plan, price in SANDBOX.items()}


# --- Price-id resolution rules ---

def test_production_defaults_are_exactly_the_live_price_ids():
    assert LIVE == {
        "starter": "pri_01m2gvtqa1h6ecyq45nt61wkk8",
        "growth": "pri_01m2gw4307t3zt670b86mfzs5d",
        "pro": "pri_01m2gw98h023yskcr1cfw3qhw6",
    }
    assert config.resolve_paddle_price_ids("production", {}) == (LIVE, [])
    # The running test app itself uses the unchanged production defaults.
    assert config.PADDLE_ENVIRONMENT == "production"
    assert config.PADDLE_PRICE_IDS == LIVE
    assert paddle_webhooks.PADDLE_PRICE_ID_TO_PLAN_CODE == {v: k for k, v in LIVE.items()}


def test_sandbox_uses_only_its_own_price_ids():
    assert config.resolve_paddle_price_ids("sandbox", SANDBOX_ENV) == (SANDBOX, [])


@pytest.mark.parametrize("missing", list(SANDBOX_ENV))
def test_sandbox_never_falls_back_to_live_ids(missing):
    environ = {k: v for k, v in SANDBOX_ENV.items() if k != missing}
    ids, problems = config.resolve_paddle_price_ids("sandbox", environ)
    assert ids == {}
    assert any(missing in p and "required" in p for p in problems)


def test_sandbox_rejects_a_live_price_id():
    environ = dict(SANDBOX_ENV, PADDLE_PRICE_ID_GROWTH=LIVE["growth"])
    ids, problems = config.resolve_paddle_price_ids("sandbox", environ)
    assert ids == {} and any("LIVE price id" in p for p in problems)


@pytest.mark.parametrize("bad", ["pro_01m2gw98h023yskcr1cfw3qhw6", "pri_short", "PRI_01M2GW98H023YSKCR1CFW3QHW6", "pri_01m2gw98h023yskcr1cfw3qhw6;x"])
def test_malformed_price_ids_are_rejected_in_both_environments(bad):
    for environment in ("production", "sandbox"):
        ids, problems = config.resolve_paddle_price_ids(environment, dict(SANDBOX_ENV, PADDLE_PRICE_ID_PRO=bad))
        assert ids == {} and any("not a valid Paddle price id" in p for p in problems)


def test_duplicate_price_ids_are_rejected():
    environ = dict(SANDBOX_ENV, PADDLE_PRICE_ID_PRO=SANDBOX["growth"])
    ids, problems = config.resolve_paddle_price_ids("sandbox", environ)
    assert ids == {} and any("must all be different" in p for p in problems)


@pytest.mark.parametrize("environment", ["live", "staging", "test", "Production "])
def test_unknown_paddle_environment_is_rejected(environment):
    ids, problems = config.resolve_paddle_price_ids(environment, {})
    assert ids == {} and problems


# --- Startup refuses invalid configuration (real process) ---

def _start(tmp_path, extra_env, code="from app import config; config.validate_config(); print('STARTED')"):
    env = {k: v for k, v in os.environ.items() if not k.startswith("PADDLE_PRICE_ID_") and k != "PADDLE_ENVIRONMENT"}
    env.update({
        "GEMINI_API_KEY": "AIzaSTAGINGCONFIGTEST000000000000000",
        "ADMIN_API_KEY": "staging-config-test-admin-key-0000",
        "DATABASE_URL": f"sqlite:///{tmp_path / 'cfg.db'}",
        "LOG_DIR": str(tmp_path / "logs"),
    })
    env.update(extra_env)
    return subprocess.run([sys.executable, "-c", textwrap.dedent(code)], cwd=BACKEND_DIR, env=env,
                          capture_output=True, text=True, timeout=120)


def test_production_starts_with_no_paddle_variables(tmp_path):
    result = _start(tmp_path, {})
    assert result.returncode == 0 and "STARTED" in result.stdout, result.stdout + result.stderr


@pytest.mark.parametrize("extra, message", [
    ({"PADDLE_ENVIRONMENT": "sandbox"}, "PADDLE_PRICE_ID_STARTER is required"),
    ({"PADDLE_ENVIRONMENT": "sandbox", **dict(SANDBOX_ENV, PADDLE_PRICE_ID_PRO=LIVE["pro"])}, "is a LIVE price id"),
    ({"PADDLE_ENVIRONMENT": "staging"}, "PADDLE_ENVIRONMENT must be one of"),
    ({"PADDLE_PRICE_ID_GROWTH": "not-a-price"}, "not a valid Paddle price id"),
])
def test_invalid_paddle_configuration_stops_the_server(tmp_path, extra, message):
    result = _start(tmp_path, extra)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "STARTUP FAILED" in result.stdout and message in result.stdout
    assert "STARTED" not in result.stdout


def test_sandbox_configuration_is_wired_into_webhooks_and_signup(tmp_path):
    code = """
        import json
        from app import config, paddle_webhooks
        from app.routers import signup
        config.validate_config()
        print(json.dumps([config.PADDLE_ENVIRONMENT, paddle_webhooks.PADDLE_PRICE_ID_TO_PLAN_CODE,
                          signup.PLAN_CODE_TO_PADDLE_PRICE_ID]))
    """
    result = _start(tmp_path, {"PADDLE_ENVIRONMENT": "sandbox", **SANDBOX_ENV}, code)
    assert result.returncode == 0, result.stdout + result.stderr
    environment, webhook_map, signup_map = json.loads(result.stdout.strip().splitlines()[-1])
    assert environment == "sandbox"
    assert webhook_map == {v: k for k, v in SANDBOX.items()}
    assert signup_map == SANDBOX
    assert not set(webhook_map) & set(LIVE.values())


# --- Sandbox isolation through the real API (in-process) ---

@pytest.fixture()
def fake(monkeypatch):
    configure_email(monkeypatch)
    return FakeResend(monkeypatch)


@pytest.fixture()
def sandbox(monkeypatch):
    """The same values app/config.py computes for PADDLE_ENVIRONMENT=sandbox
    (wiring proven by the subprocess test above)."""
    ids, problems = config.resolve_paddle_price_ids("sandbox", SANDBOX_ENV)
    assert not problems
    monkeypatch.setattr(config, "PADDLE_ENVIRONMENT", "sandbox")
    monkeypatch.setattr(config, "PADDLE_PRICE_IDS", ids)
    monkeypatch.setattr(paddle_webhooks, "PADDLE_PRICE_ID_TO_PLAN_CODE", {v: k for k, v in ids.items()})
    monkeypatch.setattr(signup_router, "PLAN_CODE_TO_PADDLE_PRICE_ID", dict(ids))


def _checkout(client, fake, plan="growth"):
    email = unique_email()
    assert signup(client, email, plan=plan).status_code == 202
    verified = verify(client, fake, email)
    return verified, start_checkout(client, verified, plan)


def _subscription(restaurant_id):
    from app.database import SessionLocal
    db = SessionLocal()
    try:
        sub = db.query(models.Subscription).filter_by(restaurant_id=restaurant_id).one()
        unknown = (db.query(models.SubscriptionEvent)
                   .filter_by(restaurant_id=restaurant_id, event_type="paddle_unknown_price_id").count())
        return sub.plan_code, sub.status, unknown
    finally:
        db.close()


def test_production_checkout_reports_live_price_and_environment(client, fake):
    _, checkout = _checkout(client, fake, "pro")
    assert checkout["price_id"] == LIVE["pro"]
    assert checkout["paddle_environment"] == "production"


def test_sandbox_checkout_reports_sandbox_price_and_environment(client, fake, sandbox):
    _, checkout = _checkout(client, fake, "pro")
    assert checkout["price_id"] == SANDBOX["pro"]
    assert checkout["paddle_environment"] == "sandbox"


def test_sandbox_dashboard_checkout_session_returns_sandbox_ids(client, admin_headers, second_restaurant, sandbox):
    body = client.post(f"/admin/restaurant/{second_restaurant}/checkout-session", headers=admin_headers).json()
    assert body["paddle_environment"] == "sandbox"
    assert body["price_ids"] == SANDBOX


def test_sandbox_webhook_never_maps_a_live_price_id(client, fake, sandbox):
    verified, checkout = _checkout(client, fake, "growth")
    rid = verified["restaurant_id"]
    plan_before = _subscription(rid)[0]
    assert post_paddle(client, subscription_created(checkout["checkout_token"], price_id=LIVE["pro"])).status_code == 200
    plan_after, _, unknown = _subscription(rid)
    assert plan_after == plan_before  # never upgraded by a live price
    assert unknown == 1


def test_sandbox_webhook_maps_its_own_price_id(client, fake, sandbox):
    verified, checkout = _checkout(client, fake, "growth")
    assert post_paddle(client, subscription_created(checkout["checkout_token"], price_id=SANDBOX["pro"])).status_code == 200
    plan, status, unknown = _subscription(verified["restaurant_id"])
    assert (plan, status, unknown) == ("pro", "active", 0)


def test_production_webhook_never_maps_a_sandbox_price_id(client, fake):
    verified, checkout = _checkout(client, fake, "growth")
    rid = verified["restaurant_id"]
    plan_before = _subscription(rid)[0]
    assert post_paddle(client, subscription_created(checkout["checkout_token"], price_id=SANDBOX["pro"])).status_code == 200
    plan_after, _, unknown = _subscription(rid)
    assert plan_after == plan_before and unknown == 1


# --- frontend/api/paddle-config.js, executed with Node ---

NODE = shutil.which("node")
_RUN_CONFIG_JS = """
const path = process.argv[1];
const env = JSON.parse(process.argv[2]);
process.env = env;
const handler = require(path);
let body = "", headers = {}, status = 0;
const res = {
  setHeader(k, v) { headers[k] = v; },
  status(s) { status = s; return this; },
  send(b) { body = b; },
};
handler({}, res);
const sandbox = { window: {} };
require("vm").runInNewContext(body, sandbox);
console.log(JSON.stringify({ status, headers, window: sandbox.window }));
"""


def _paddle_config(env):
    if NODE is None:
        pytest.skip("node is not installed")
    result = subprocess.run([NODE, "-e", _RUN_CONFIG_JS, str(PADDLE_CONFIG_JS), json.dumps(env)],
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_paddle_config_production_defaults_are_unchanged():
    out = _paddle_config({"PADDLE_CLIENT_TOKEN": "live_exampletoken"})
    assert out["status"] == 200
    assert out["headers"]["Cache-Control"] == "no-store"
    assert out["window"] == {
        "PADDLE_CLIENT_TOKEN": "live_exampletoken",
        "PADDLE_ENVIRONMENT": "production",
        "PADDLE_PRICE_IDS": LIVE,
    }


def test_paddle_config_sandbox_emits_sandbox_ids():
    out = _paddle_config({"PADDLE_CLIENT_TOKEN": "test_exampletoken", "PADDLE_ENVIRONMENT": "sandbox", **SANDBOX_ENV})
    assert out["window"] == {
        "PADDLE_CLIENT_TOKEN": "test_exampletoken",
        "PADDLE_ENVIRONMENT": "sandbox",
        "PADDLE_PRICE_IDS": SANDBOX,
    }


@pytest.mark.parametrize("env", [
    {"PADDLE_ENVIRONMENT": "sandbox"},                                               # no sandbox ids
    {"PADDLE_ENVIRONMENT": "sandbox", **dict(SANDBOX_ENV, PADDLE_PRICE_ID_STARTER=LIVE["starter"])},
    {"PADDLE_ENVIRONMENT": "sandbox", **dict(SANDBOX_ENV, PADDLE_PRICE_ID_PRO=SANDBOX["growth"])},
    {"PADDLE_PRICE_ID_GROWTH": "pri_bad"},
    {"PADDLE_ENVIRONMENT": "staging"},
])
def test_paddle_config_invalid_configuration_disables_checkout(env):
    out = _paddle_config({"PADDLE_CLIENT_TOKEN": "test_or_live_token", **env})
    assert out["window"]["PADDLE_CLIENT_TOKEN"] == ""
    assert out["window"]["PADDLE_PRICE_IDS"] is None


# --- Client IP: headers no trusted proxy wrote are never used ---

SPOOF_HEADERS = {
    "x-real-ip": "198.51.100.7",
    "x-forwarded-for": "198.51.100.8",
    "forwarded": "for=198.51.100.9",
    "cf-connecting-ip": "198.51.100.10",
    "true-client-ip": "198.51.100.11",
    "x-client-ip": "198.51.100.12",
}


def _request(peer, headers):
    return Request({"type": "http", "method": "GET", "path": "/", "query_string": b"",
                    "headers": [(k.encode(), v.encode()) for k, v in headers.items()],
                    "client": (peer, 1234)})


def test_no_client_ip_header_is_trusted_by_default(monkeypatch):
    monkeypatch.setattr(config, "TRUSTED_PROXY_NETWORKS", [])
    assert client_ip(_request("100.64.3.4", SPOOF_HEADERS)) == "100.64.3.4"


def test_x_real_ip_is_ignored_even_from_a_trusted_proxy(monkeypatch):
    import ipaddress
    monkeypatch.setattr(config, "TRUSTED_PROXY_NETWORKS", [ipaddress.ip_network("10.0.0.0/8")])
    headers = {k: v for k, v in SPOOF_HEADERS.items() if k != "x-forwarded-for"}
    assert client_ip(_request("10.1.2.3", headers)) == "10.1.2.3"


def test_untrusted_peer_cannot_supply_any_client_ip_header(monkeypatch):
    import ipaddress
    monkeypatch.setattr(config, "TRUSTED_PROXY_NETWORKS", [ipaddress.ip_network("10.0.0.0/8")])
    assert client_ip(_request("203.0.113.50", SPOOF_HEADERS)) == "203.0.113.50"


@contextmanager
def _browser(ip):
    with TestClient(app, client=(ip, 50000)) as c:
        yield c


def test_rotating_x_real_ip_cannot_evade_the_login_rate_limit(monkeypatch):
    monkeypatch.setattr(config, "TRUSTED_PROXY_NETWORKS", [])
    with _browser("203.0.113.60") as attacker:
        statuses = [
            attacker.post("/auth/login", json={"email": unique_email(), "password": "x" * 12},
                          headers={"Origin": "http://localhost:3000", "X-Real-IP": f"198.51.100.{i}"}).status_code
            for i in range(11)
        ]
    assert statuses[-1] == 429
