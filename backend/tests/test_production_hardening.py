"""
Receptionist Task 18 — security and production hardening regressions.

  - APP_ENV=staging/production refuses development defaults at startup
    (SQLite, short keys, missing signup secret, http frontend, half-configured
    WhatsApp / Paddle) and switches the API docs off; never echoes a secret;
  - every API response carries a strict Content-Security-Policy;
  - the Gemini client has a request timeout; PostgreSQL connections have a
    connect timeout and are recycled;
  - secrets never appear in API responses;
  - plus cross-cutting regressions (CSRF bypass attempts, malformed sessions,
    rate limits, unsafe input) checked through the real API.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import config, llm
from app.main import app
from phase1_support import create_password_user, login, unique_email

BACKEND = Path(__file__).resolve().parent.parent
GOOD = dict(app_env="production", database_url="postgresql://u:p@db.internal:5432/jantar",
            admin_api_key="k" * 40, admin_api_key_previous="", activation_secret="a" * 40,
            frontend_base_url="https://jantarai.com", whatsapp_access_token="", whatsapp_app_secret="",
            paddle_checkout_secret="", paddle_webhook_secret="", mfa_encryption_key="e" * 40)


# --- Deployed-environment rules (pure function) --------------------------------------

def test_development_keeps_every_local_default():
    assert config.deployed_environment_problems(**{**GOOD, "app_env": "development",
                                                   "database_url": "sqlite:///x.db", "admin_api_key": "short",
                                                   "activation_secret": "", "frontend_base_url": ""}) == []


def test_a_complete_production_configuration_passes():
    assert config.deployed_environment_problems(**GOOD) == []
    assert config.deployed_environment_problems(**{**GOOD, "app_env": "staging",
                                                   "frontend_base_url": "https://staging.jantarai.com"}) == []


@pytest.mark.parametrize("override, fragment", [
    ({"database_url": "sqlite:////app/restaurant.db"}, "PostgreSQL"),
    ({"admin_api_key": "x" * 20}, "ADMIN_API_KEY to be at least 32"),
    ({"admin_api_key_previous": "short-old-key"}, "ADMIN_API_KEY_PREVIOUS"),
    ({"activation_secret": ""}, "ACTIVATION_TOKEN_SECRET"),
    ({"frontend_base_url": "http://jantarai.com"}, "https://"),
    ({"whatsapp_access_token": "EAAtoken"}, "WHATSAPP_APP_SECRET"),
    ({"paddle_checkout_secret": "pcs"}, "PADDLE_WEBHOOK_SECRET"),
    ({"app_env": "prod"}, "APP_ENV must be one of"),
    ({"mfa_encryption_key": ""}, "MFA_ENCRYPTION_KEY"),          # Receptionist Task 19
    ({"mfa_encryption_key": "short"}, "MFA_ENCRYPTION_KEY"),
])
def test_unsafe_production_settings_are_refused(override, fragment):
    problems = config.deployed_environment_problems(**{**GOOD, **override})
    assert len(problems) == 1 and fragment in problems[0]


def test_problem_messages_never_contain_secret_values():
    secrets_in = {"admin_api_key": "ADMINSECRETVALUE123", "admin_api_key_previous": "OLDSECRET9",
                  "activation_secret": "ACTSECRET", "database_url": "sqlite:///SECRETPATHVALUE.db",
                  "whatsapp_access_token": "WATOKENVALUE", "paddle_checkout_secret": "PADDLESECRETVALUE"}
    text = " ".join(config.deployed_environment_problems(**{**GOOD, **secrets_in}))
    for value in secrets_in.values():
        assert value not in text


# --- The real process ----------------------------------------------------------------------

def _start(tmp_path, **env):
    base = {k: v for k, v in os.environ.items() if not k.startswith(("APP_ENV", "DATABASE_URL", "ADMIN_API_KEY", "MFA_",
                                                                    "ACTIVATION_TOKEN", "FRONTEND_BASE_URL",
                                                                    "WHATSAPP_", "PADDLE_", "DISABLE_DOCS"))}
    base.update({"GEMINI_API_KEY": "AIzaPRODTESTKEY000000000000000000000", "LOG_DIR": str(tmp_path),
                 "BACKGROUND_JOBS_ENABLED": "false"}, **env)
    script = ("from fastapi.testclient import TestClient\n"
              "from app.main import app\n"
              "c = TestClient(app)\n"
              "print('RESULT', c.get('/docs').status_code, c.get('/openapi.json').status_code)\n")
    return subprocess.run([sys.executable, "-c", script], cwd=BACKEND, env=base, capture_output=True, text=True,
                          timeout=120)


def test_production_refuses_to_start_on_sqlite_and_never_prints_the_key(tmp_path):
    key = "PRODADMINKEY-" + "z" * 40
    result = _start(tmp_path, APP_ENV="production", ADMIN_API_KEY=key, DATABASE_URL="sqlite:///" + str(tmp_path / "x.db"),
                    ACTIVATION_TOKEN_SECRET="s" * 40, FRONTEND_BASE_URL="https://jantarai.com")
    assert result.returncode == 1
    assert "STARTUP FAILED" in result.stdout and "requires DATABASE_URL to point at PostgreSQL" in result.stdout
    assert key not in result.stdout + result.stderr


def test_production_with_safe_settings_starts_with_docs_switched_off(tmp_path):
    result = _start(tmp_path, APP_ENV="production", ADMIN_API_KEY="p" * 40,
                    DATABASE_URL="postgresql://jantar:pw@127.0.0.1:1/jantar_not_contacted",
                    ACTIVATION_TOKEN_SECRET="s" * 40, FRONTEND_BASE_URL="https://jantarai.com",
                    ALLOWED_ORIGINS="https://jantarai.com", MFA_ENCRYPTION_KEY="m" * 40)
    assert result.returncode == 0, result.stdout[-2000:] + result.stderr[-2000:]
    assert "RESULT 404 404" in result.stdout


def test_development_still_serves_docs(tmp_path):
    result = _start(tmp_path, ADMIN_API_KEY="d" * 40, DATABASE_URL="sqlite:///" + str(tmp_path / "dev.db"))
    assert result.returncode == 0 and "RESULT 200 200" in result.stdout


# --- Headers, timeouts, connections ---------------------------------------------------------------

@pytest.mark.parametrize("path", ["/health", "/widget/nope/config", "/admin/me", "/static/widget/widget.js"])
def test_every_api_response_has_a_strict_csp(client, path):
    csp = client.get(path).headers.get("content-security-policy", "")
    assert "default-src 'none'" in csp and "frame-ancestors 'none'" in csp


def test_docs_pages_keep_working_in_development(client):
    assert client.get("/docs").status_code == 200
    assert "content-security-policy" not in client.get("/docs").headers


def test_gemini_requests_have_a_timeout():
    assert config.GEMINI_TIMEOUT_SECONDS == 30
    assert llm.client._api_client._http_options.timeout == 30_000


def test_postgres_connections_have_a_connect_timeout_and_are_recycled(tmp_path):
    script = ("from sqlalchemy import event\n"
              "from app import database as d\n"
              "seen = {}\n"
              "event.listen(d.engine, 'do_connect', lambda dialect, rec, cargs, cparams: seen.update(cparams))\n"
              "try:\n    d.engine.connect()\nexcept Exception:\n    pass\n"
              "print('RESULT', d.engine.pool._recycle, d.engine.pool._pre_ping, seen.get('connect_timeout'))\n")
    env = dict(os.environ, DATABASE_URL="postgresql://u:p@127.0.0.1:1/never_contacted", LOG_DIR=str(tmp_path),
               GEMINI_API_KEY="AIzaX", ADMIN_API_KEY="x" * 40)
    out = subprocess.run([sys.executable, "-c", script], cwd=BACKEND, env=env, capture_output=True, text=True)
    assert "RESULT 1800 True 10" in out.stdout, out.stdout[-500:] + out.stderr[-1500:]


# --- Secrets never leave the server -------------------------------------------------------------------

def test_no_response_ever_contains_a_server_secret(client, admin_headers, second_restaurant):
    responses = [client.get(p, headers=admin_headers).text for p in (
        "/admin/me", "/admin/platform/admin-users", "/admin/platform/restaurants", f"/admin/restaurant/{second_restaurant}",
        "/signup/config", "/health")]
    blob = "\n".join(responses)
    for secret in (config.ADMIN_API_KEY, config.GEMINI_API_KEY):
        assert secret and secret not in blob
    assert "key_hash" not in blob and "password_hash" not in blob


# --- Cross-cutting regressions through the real API --------------------------------------------------------

@pytest.fixture()
def owner_session(second_restaurant, db):
    email = unique_email("hardening-owner")
    create_password_user(db, email, "hardening passphrase", restaurant_roles=[(second_restaurant, "owner")])
    with TestClient(app, base_url="https://testserver") as c:
        token = login(c, email, "hardening passphrase").json()["csrf_token"]
        yield c, token


@pytest.mark.parametrize("headers", [{}, {"X-CSRF-Token": "forged-token"}, {"X-CSRF-Token": ""}])
def test_csrf_bypass_attempts_are_refused_and_change_nothing(owner_session, second_restaurant, headers):
    c, _ = owner_session
    before = c.get(f"/admin/restaurant/{second_restaurant}/faqs").json()
    r = c.post(f"/admin/restaurant/{second_restaurant}/faqs", json={"question": "Q?", "answer": "A."}, headers=headers)
    assert r.status_code == 403
    assert c.get(f"/admin/restaurant/{second_restaurant}/faqs").json() == before


def test_a_csrf_token_from_another_session_is_refused(owner_session, second_restaurant, db):
    c, _ = owner_session
    email = unique_email("hardening-other")
    create_password_user(db, email, "hardening passphrase", restaurant_roles=[(second_restaurant, "owner")])
    with TestClient(app, base_url="https://testserver") as other:
        their_token = login(other, email, "hardening passphrase").json()["csrf_token"]
    r = c.post(f"/admin/restaurant/{second_restaurant}/faqs", json={"question": "Q?", "answer": "A."},
               headers={"X-CSRF-Token": their_token})
    assert r.status_code == 403


@pytest.mark.parametrize("cookie", ["garbage", "sess_" + "0" * 32 + "." + "A" * 43, "x" * 4000, "'; DROP TABLE x;--"])
def test_malformed_or_forged_session_cookies_are_unauthenticated(second_restaurant, cookie):
    with TestClient(app, base_url="https://testserver") as c:
        c.cookies.set("__Host-session", cookie)
        assert c.get(f"/admin/restaurant/{second_restaurant}").status_code == 401


def test_admin_api_rate_limit_is_enforced(client):
    statuses = [client.get("/admin/me", headers={"X-Admin-API-Key": "wrong-key-" + "x" * 30}).status_code
                for _ in range(35)]
    assert 429 in statuses and statuses.index(429) <= 30


@pytest.mark.parametrize("value", ["' OR 1=1 --", "1; DROP TABLE bookings", "<script>alert(1)</script>", "\x00\x01"])
def test_hostile_input_is_stored_as_text_or_rejected_never_executed(client, admin_headers, second_restaurant, value):
    r = client.post(f"/admin/restaurant/{second_restaurant}/faqs", headers=admin_headers,
                    json={"question": value, "answer": value})
    assert r.status_code in (200, 201, 422)
    assert client.get(f"/admin/restaurant/{second_restaurant}/bookings", headers=admin_headers).status_code == 200
    if r.status_code < 300:
        assert any(f["question"] == value for f in client.get(f"/admin/restaurant/{second_restaurant}/faqs",
                                                                headers=admin_headers).json())


def test_unhandled_errors_never_leak_internals(monkeypatch, client):
    from app import llm as llm_module

    def boom(**kwargs):
        raise RuntimeError("password=hunter2 at db.internal:5432")

    monkeypatch.setattr(llm_module.client.models, "generate_content", boom)
    monkeypatch.setattr(config, "DEMO_CHAT_RESTAURANT_ID", 1)
    r = client.post("/chat", json={"message": "hi"})
    assert r.status_code == 500 and "hunter2" not in r.text and "db.internal" not in r.text
    assert json.loads(r.text) == {"detail": "Sorry, something went wrong on our end. Please try again shortly."}


# --- Task 19: staging can't use live Paddle or another environment's database ---------

@pytest.mark.parametrize("app_env, paddle_environment, ok", [
    ("staging", "sandbox", True), ("staging", "production", False),
    ("production", "production", True), ("production", "sandbox", False),
])
def test_app_env_and_paddle_environment_must_match(app_env, paddle_environment, ok):
    front = "https://staging.jantarai.com" if app_env == "staging" else "https://jantarai.com"
    problems = config.deployed_environment_problems(**{**GOOD, "app_env": app_env, "frontend_base_url": front,
                                                       "paddle_environment": paddle_environment})
    assert (problems == []) is ok
    if not ok:
        assert "PADDLE_ENVIRONMENT" in " ".join(problems)


@pytest.mark.parametrize("url, ok", [
    ("postgresql://postgres:pw@postgres.railway.internal:5432/railway", True),   # private reference
    ("postgresql://postgres:pw@shuttle.proxy.rlwy.net:41234/railway", False),     # public proxy
    ("postgresql://postgres:pw@PROXY.RLWY.NET:5432/railway", False),
])
def test_staging_refuses_a_public_railway_database_address(url, ok):
    problems = config.deployed_environment_problems(**{**GOOD, "app_env": "staging", "database_url": url,
                                                       "frontend_base_url": "https://staging.jantarai.com",
                                                       "paddle_environment": "sandbox"})
    assert (problems == []) is ok
    assert "pw" not in " ".join(problems)                         # never echoes the password


STAGING_SAFE = dict(APP_ENV="staging", ADMIN_API_KEY="p" * 40,
                    DATABASE_URL="postgresql://jantar:pw@postgres.railway.internal:5432/railway",
                    ACTIVATION_TOKEN_SECRET="s" * 40, FRONTEND_BASE_URL="https://staging.jantarai.com",
                    ALLOWED_ORIGINS="https://staging.jantarai.com", MFA_ENCRYPTION_KEY="m" * 40,
                    PADDLE_ENVIRONMENT="sandbox", PADDLE_PRICE_ID_STARTER="pri_" + "a" * 26,
                    PADDLE_PRICE_ID_GROWTH="pri_" + "b" * 26, PADDLE_PRICE_ID_PRO="pri_" + "c" * 26)


def test_a_complete_staging_configuration_starts(tmp_path):
    result = _start(tmp_path, **STAGING_SAFE)
    assert result.returncode == 0, result.stdout[-2000:] + result.stderr[-2000:]
    assert "RESULT 404 404" in result.stdout                      # docs off on staging too


@pytest.mark.parametrize("override, fragment", [
    ({"PADDLE_ENVIRONMENT": "production", "PADDLE_PRICE_ID_STARTER": "", "PADDLE_PRICE_ID_GROWTH": "",
      "PADDLE_PRICE_ID_PRO": ""}, "PADDLE_ENVIRONMENT"),           # forgot sandbox: live Paddle refused
    ({"DATABASE_URL": "postgresql://jantar:pw@shuttle.proxy.rlwy.net:41234/railway"}, "private reference"),
])
def test_staging_server_refuses_to_start_on_live_paddle_or_a_public_database(tmp_path, override, fragment):
    result = _start(tmp_path, **{**STAGING_SAFE, **override})
    assert result.returncode == 1 and fragment in result.stdout
