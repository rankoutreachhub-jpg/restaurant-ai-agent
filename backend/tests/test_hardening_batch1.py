"""
Hardening Batch 1 — backend regression tests.

S1  Signup checkout refuses a page/backend Paddle environment mismatch
    BEFORE anything is recorded: no plan change, no checkout_started_at,
    no audit event, no checkout token.
S3  FRONTEND_BASE_URL must be an explicitly allowed credentialed origin,
    and a Jantar production/staging frontend may only be configured on a
    backend in the matching Paddle environment (startup fails otherwise).

No real Paddle, email or network access.
"""

import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from app import config, models, paddle_checkout_tokens, paddle_webhooks
from app.database import SessionLocal
from app.routers import signup as signup_router
from phase1_support import ORIGIN, FakeResend, configure_email, signup, unique_email, verify

BACKEND_DIR = Path(__file__).resolve().parent.parent
LIVE = dict(config.LIVE_PADDLE_PRICE_IDS)
SANDBOX = {plan: "pri_" + ("sbx" + plan).ljust(26, "0") for plan in LIVE}
SANDBOX_ENV = {f"PADDLE_PRICE_ID_{plan.upper()}": price for plan, price in SANDBOX.items()}


@pytest.fixture()
def fake(monkeypatch):
    configure_email(monkeypatch)
    return FakeResend(monkeypatch)


@pytest.fixture()
def sandbox_backend(monkeypatch):
    ids, problems = config.resolve_paddle_price_ids("sandbox", SANDBOX_ENV)
    assert not problems
    monkeypatch.setattr(config, "PADDLE_ENVIRONMENT", "sandbox")
    monkeypatch.setattr(config, "PADDLE_PRICE_IDS", ids)
    monkeypatch.setattr(paddle_webhooks, "PADDLE_PRICE_ID_TO_PLAN_CODE", {v: k for k, v in ids.items()})
    monkeypatch.setattr(signup_router, "PLAN_CODE_TO_PADDLE_PRICE_ID", dict(ids))


@pytest.fixture()
def issued_tokens(monkeypatch):
    """Records every checkout token the signup router issues."""
    issued = []
    real = paddle_checkout_tokens.issue_checkout_token

    def spy(restaurant_id):
        issued.append(restaurant_id)
        return real(restaurant_id)

    monkeypatch.setattr(signup_router, "issue_checkout_token", spy)
    return issued


def _verified(client, fake, plan="starter"):
    email = unique_email()
    assert signup(client, email, plan=plan).status_code == 202
    return verify(client, fake, email)


def _start(client, verified, plan="growth", **extra):
    body = {"continuation_token": verified["continuation_token"], "plan_code": plan, **extra}
    return client.post(f"/signup/{verified['restaurant_id']}/start-checkout", json=body, headers={"Origin": ORIGIN})


def _state(restaurant_id):
    db = SessionLocal()
    try:
        row = db.query(models.PendingSignup).filter_by(restaurant_id=restaurant_id).one()
        sub = db.query(models.Subscription).filter_by(restaurant_id=restaurant_id).one()
        started_events = (db.query(models.AuditEvent)
                          .filter_by(restaurant_id=restaurant_id, action="signup.checkout_started").count())
        return row.checkout_started_at, sub.plan_code, started_events
    finally:
        db.close()


# --- S1: checkout ordering ---

def test_production_page_and_backend_start_checkout(client, fake, issued_tokens):
    verified = _verified(client, fake)
    response = _start(client, verified, "growth", paddle_environment="production")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["paddle_environment"] == "production" and body["price_id"] == LIVE["growth"]
    started_at, plan, events = _state(verified["restaurant_id"])
    assert started_at is not None and plan == "growth" and events == 1
    assert issued_tokens == [verified["restaurant_id"]]


def test_staging_page_and_backend_start_checkout(client, fake, issued_tokens, sandbox_backend):
    verified = _verified(client, fake)
    response = _start(client, verified, "pro", paddle_environment="sandbox")
    assert response.status_code == 200, response.text
    assert response.json()["price_id"] == SANDBOX["pro"]
    assert _state(verified["restaurant_id"])[0] is not None
    assert issued_tokens == [verified["restaurant_id"]]


@pytest.mark.parametrize("backend, page", [("production", "sandbox"), ("sandbox", "production")])
def test_environment_mismatch_records_nothing_and_issues_no_token(
    client, fake, issued_tokens, monkeypatch, backend, page
):
    if backend == "sandbox":
        monkeypatch.setattr(config, "PADDLE_ENVIRONMENT", "sandbox")
    verified = _verified(client, fake, plan="starter")
    response = _start(client, verified, "pro", paddle_environment=page)
    assert response.status_code == 409
    assert response.json() == {"detail": "checkout_environment_mismatch"}
    started_at, plan, events = _state(verified["restaurant_id"])
    assert started_at is None          # still eligible for abandoned-signup cleanup
    assert plan == "starter"           # plan not changed
    assert events == 0                 # no "checkout started" audit event
    assert issued_tokens == []         # no checkout token created


def test_mismatch_never_bypasses_session_validation(client, fake, issued_tokens):
    """A bad continuation token gets the uniform invalid-session answer,
    not the environment answer (no probing of signups)."""
    verified = _verified(client, fake)
    bad = dict(verified, continuation_token="x" * 43)
    response = _start(client, bad, "growth", paddle_environment="sandbox")
    assert response.status_code != 409 and response.json()["detail"] != "checkout_environment_mismatch"
    assert issued_tokens == []


def test_omitted_environment_keeps_previous_behaviour(client, fake, issued_tokens):
    verified = _verified(client, fake)
    assert _start(client, verified, "growth").status_code == 200
    assert issued_tokens == [verified["restaurant_id"]]


@pytest.mark.parametrize("value", ["staging", "live", "", "PRODUCTION"])
def test_unknown_environment_value_is_rejected(client, fake, issued_tokens, value):
    verified = _verified(client, fake)
    assert _start(client, verified, "growth", paddle_environment=value).status_code == 422
    assert _state(verified["restaurant_id"])[0] is None
    assert issued_tokens == []


# --- S3: FRONTEND_BASE_URL validation (pure function) ---

@pytest.mark.parametrize("url, origins, paddle_env", [
    ("https://jantarai.com", ["https://jantarai.com", "https://www.jantarai.com"], "production"),
    ("https://www.jantarai.com", ["https://www.jantarai.com"], "production"),
    ("https://staging.jantarai.com", ["https://staging.jantarai.com"], "sandbox"),
    ("http://localhost:3000", ["http://localhost:3000"], "production"),
    ("http://127.0.0.1:3000", ["http://127.0.0.1:3000"], "sandbox"),
    ("", ["https://jantarai.com"], "production"),  # unset: emails disabled, not an error
])
def test_valid_frontend_base_urls(url, origins, paddle_env):
    assert config.frontend_base_url_problems(url, origins, paddle_env) == []


@pytest.mark.parametrize("url, origins, paddle_env, message", [
    ("https://staging.jantarai.com", ["https://staging.jantarai.com"], "production",
     "staging frontend on a production backend"),
    ("https://jantarai.com", ["https://jantarai.com"], "sandbox", "production frontend on a sandbox backend"),
    ("https://www.jantarai.com", ["https://www.jantarai.com"], "sandbox", "production frontend on a sandbox backend"),
    ("https://jantarai.com", ["https://www.jantarai.com"], "production", "not in ALLOWED_ORIGINS"),
    ("https://evil.example", ["https://jantarai.com"], "production", "not in ALLOWED_ORIGINS"),
    ("https://jantarai.com/app", ["https://jantarai.com"], "production", "must be an origin"),
    ("https://jantarai.com?x=1", ["https://jantarai.com"], "production", "must be an origin"),
    ("https://user@jantarai.com", ["https://jantarai.com"], "production", "must be an origin"),
    ("ftp://jantarai.com", ["https://jantarai.com"], "production", "must be an origin"),
    ("jantarai.com", ["https://jantarai.com"], "production", "must be an origin"),
    ("http://jantarai.com", ["http://jantarai.com"], "production", "must use https"),
])
def test_invalid_frontend_base_urls(url, origins, paddle_env, message):
    problems = config.frontend_base_url_problems(url, origins, paddle_env)
    assert problems and any(message in p for p in problems), problems


# --- S3: startup refuses an inconsistent configuration (real process) ---

def _start_process(tmp_path, extra_env):
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("PADDLE_PRICE_ID_") and k not in ("PADDLE_ENVIRONMENT", "ALLOWED_ORIGINS", "FRONTEND_BASE_URL")}
    env.update({
        "GEMINI_API_KEY": "AIzaBATCH1TEST0000000000000000000000",
        "ADMIN_API_KEY": "batch1-test-admin-key-0000000000",
        "DATABASE_URL": f"sqlite:///{tmp_path / 'b1.db'}",
        "LOG_DIR": str(tmp_path / "logs"),
    })
    env.update(extra_env)
    code = "from app import config; config.validate_config(); print('STARTED')"
    return subprocess.run([sys.executable, "-c", textwrap.dedent(code)], cwd=BACKEND_DIR, env=env,
                          capture_output=True, text=True, timeout=120)


@pytest.mark.parametrize("extra", [
    {"ALLOWED_ORIGINS": "https://jantarai.com,https://www.jantarai.com", "FRONTEND_BASE_URL": "https://jantarai.com"},
    {"ALLOWED_ORIGINS": "https://staging.jantarai.com", "FRONTEND_BASE_URL": "https://staging.jantarai.com",
     "PADDLE_ENVIRONMENT": "sandbox", **SANDBOX_ENV},
    {"ALLOWED_ORIGINS": "http://localhost:3000", "FRONTEND_BASE_URL": "http://localhost:3000/"},
    {"ALLOWED_ORIGINS": "https://jantarai.com"},  # FRONTEND_BASE_URL unset
])
def test_consistent_configuration_starts(tmp_path, extra):
    result = _start_process(tmp_path, extra)
    assert result.returncode == 0 and "STARTED" in result.stdout, result.stdout + result.stderr


@pytest.mark.parametrize("extra, message", [
    ({"ALLOWED_ORIGINS": "https://staging.jantarai.com", "FRONTEND_BASE_URL": "https://staging.jantarai.com"},
     "staging frontend on a production backend"),
    ({"ALLOWED_ORIGINS": "https://jantarai.com", "FRONTEND_BASE_URL": "https://jantarai.com",
      "PADDLE_ENVIRONMENT": "sandbox", **SANDBOX_ENV}, "production frontend on a sandbox backend"),
    ({"ALLOWED_ORIGINS": "https://jantarai.com", "FRONTEND_BASE_URL": "https://unlisted.example"},
     "not in ALLOWED_ORIGINS"),
])
def test_inconsistent_configuration_stops_the_server(tmp_path, extra, message):
    result = _start_process(tmp_path, extra)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "STARTUP FAILED" in result.stdout and message in result.stdout
    assert "STARTED" not in result.stdout
