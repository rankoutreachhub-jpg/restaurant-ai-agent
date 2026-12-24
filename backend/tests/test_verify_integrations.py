"""
ops/verify_integrations.py (Receptionist Task 19).

EVERY test here is a MOCKED TEST ONLY: external services are replaced by
fakes, so these tests prove the tool's logic and safety rules -- they are
never evidence that a real integration works. Only running the tool with
real staging credentials can report REAL / SANDBOX TEST PASSED.
"""

import importlib.util
from pathlib import Path

import httpx
import pytest

SPEC = importlib.util.spec_from_file_location(
    "verify_integrations", Path(__file__).resolve().parent.parent / "ops" / "verify_integrations.py")
vi = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(vi)

ALL_VARS = ["GEMINI_API_KEY", "RESEND_API_KEY", "EMAIL_FROM", "WHATSAPP_ACCESS_TOKEN", "WHATSAPP_APP_SECRET",
            "WHATSAPP_VERIFY_TOKEN", "INTEGRATION_TEST_WHATSAPP_PHONE_NUMBER_ID", "PADDLE_CHECKOUT_TOKEN_SECRET",
            "SENTRY_ENVIRONMENT", "DATABASE_URL", "ADMIN_API_KEY", "ACTIVATION_TOKEN_SECRET", "MFA_ENCRYPTION_KEY",
            "ADMIN_API_KEY_BREAK_GLASS", "FRONTEND_BASE_URL", "ALLOWED_ORIGINS", "FORWARDED_ALLOW_IPS",
            "PADDLE_PRICE_ID_STARTER", "PADDLE_PRICE_ID_GROWTH", "PADDLE_PRICE_ID_PRO",
            "PADDLE_ENVIRONMENT", "PADDLE_SANDBOX_API_KEY", "PADDLE_WEBHOOK_SECRET", "TURNSTILE_SITE_KEY",
            "TURNSTILE_SECRET_KEY", "SENTRY_DSN", "INTEGRATION_TEST_EMAIL_TO", "INTEGRATION_TEST_WHATSAPP_TO",
            "APP_ENV"]


@pytest.fixture
def clean_env(monkeypatch):
    for name in ALL_VARS:
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


class _Response:
    def __init__(self, status_code, body=None):
        self.status_code, self._body = status_code, body or {}

    def json(self):
        return self._body


def test_nothing_configured_reports_not_configured_and_never_passes(clean_env):
    results = vi.run()
    assert [r["status"] for r in results] == [vi.NOT_CONFIGURED] * 6
    assert all(r.get("owner_action") for r in results)


def test_partial_configuration_is_blocked_with_the_missing_name(clean_env):
    clean_env.setenv("RESEND_API_KEY", "re_fake")
    result = vi.check_resend()
    assert result["status"] == vi.BLOCKED and "EMAIL_FROM" in result["detail"]


def test_production_is_refused(clean_env):
    clean_env.setenv("APP_ENV", "production")
    with pytest.raises(SystemExit, match="production"):
        vi.run()


def test_paddle_never_touches_live(clean_env, monkeypatch):
    called = []
    monkeypatch.setattr(httpx, "get", lambda *a, **k: called.append(a) or _Response(200))
    clean_env.setenv("PADDLE_ENVIRONMENT", "production")
    clean_env.setenv("PADDLE_SANDBOX_API_KEY", "pdl_sdbx_apikey_fake")
    clean_env.setenv("PADDLE_WEBHOOK_SECRET", "pdl_ntfset_fake")
    clean_env.setenv("PADDLE_CHECKOUT_TOKEN_SECRET", "c" * 40)
    assert vi.check_paddle()["status"] == vi.BLOCKED
    clean_env.setenv("PADDLE_ENVIRONMENT", "sandbox")
    clean_env.setenv("PADDLE_SANDBOX_API_KEY", "pdl_live_apikey_fake")
    assert vi.check_paddle()["status"] == vi.BLOCKED
    assert called == []


def test_turnstile_dummy_secret_proves_nothing(clean_env):
    clean_env.setenv("TURNSTILE_SITE_KEY", "1x00000000000000000000AA")
    clean_env.setenv("TURNSTILE_SECRET_KEY", "1x0000000000000000000000000000000AA")
    assert vi.check_turnstile()["status"] == vi.BLOCKED


@pytest.mark.parametrize("codes, expected", [
    (["invalid-input-response"], "REAL TEST PASSED"),       # MOCKED: shows the decision rule only
    (["invalid-input-secret"], "FAILED"),
])
def test_turnstile_decision_rule_mocked(clean_env, monkeypatch, codes, expected):
    clean_env.setenv("TURNSTILE_SITE_KEY", "0x4AAAA-site")
    clean_env.setenv("TURNSTILE_SECRET_KEY", "0x4AAAA-secret-value-do-not-print")
    monkeypatch.setattr(httpx, "post", lambda *a, **k: _Response(200, {"success": False, "error-codes": codes}))
    result = vi.check_turnstile()
    assert result["status"] == expected and "do-not-print" not in str(result)


def test_whatsapp_without_send_flag_never_sends_and_is_not_a_pass(clean_env, monkeypatch):
    clean_env.setenv("WHATSAPP_ACCESS_TOKEN", "EAAG-secret-token")
    clean_env.setenv("WHATSAPP_APP_SECRET", "app-secret-value")
    clean_env.setenv("WHATSAPP_VERIFY_TOKEN", "verify-token-value")
    clean_env.setenv("INTEGRATION_TEST_WHATSAPP_PHONE_NUMBER_ID", "123")
    seen = {}
    monkeypatch.setattr(httpx, "get", lambda *a, **k: seen.update(k) or _Response(200, {"verified_name": "Test"}))
    monkeypatch.setattr(httpx, "post", lambda *a, **k: pytest.fail("must not send a message"))
    result = vi.check_whatsapp(send_message=False)
    assert result["status"] == vi.BLOCKED and "EAAG" not in str(result)
    assert vi.check_whatsapp(send_message=True)["status"] == vi.BLOCKED      # no owner test number
    import hashlib
    import hmac
    assert seen["params"]["appsecret_proof"] == hmac.new(b"app-secret-value", b"EAAG-secret-token",
                                                         hashlib.sha256).hexdigest()   # app secret checked too


def test_whatsapp_needs_the_webhook_secrets_the_app_requires(clean_env):
    clean_env.setenv("WHATSAPP_ACCESS_TOKEN", "EAAG-secret-token")
    clean_env.setenv("INTEGRATION_TEST_WHATSAPP_PHONE_NUMBER_ID", "123")
    result = vi.check_whatsapp()
    assert result["status"] == vi.BLOCKED
    assert "WHATSAPP_APP_SECRET" in result["detail"] and "WHATSAPP_VERIFY_TOKEN" in result["detail"]


def test_sentry_refuses_to_file_staging_events_as_production(clean_env, monkeypatch):
    clean_env.setenv("SENTRY_DSN", "https://publickey@o1.ingest.sentry.io/42")
    monkeypatch.setattr(httpx, "post", lambda *a, **k: pytest.fail("must not send"))
    assert vi.check_sentry()["status"] == vi.BLOCKED
    clean_env.setenv("SENTRY_ENVIRONMENT", "staging")
    sent = {}
    monkeypatch.setattr(httpx, "post", lambda url, **k: sent.update(url=url, **k) or _Response(200))
    result = vi.check_sentry()                                   # MOCKED: decision rule only
    assert result["status"] == vi.REAL and sent["url"] == "https://o1.ingest.sentry.io/api/42/envelope/"
    assert b'"environment": "staging"' in sent["content"] and "publickey" not in str(result)


def test_config_only_lists_names_never_secret_values_and_makes_no_calls(clean_env, monkeypatch, capsys):
    monkeypatch.setattr(httpx, "get", lambda *a, **k: pytest.fail("no network in --config-only"))
    monkeypatch.setattr(httpx, "post", lambda *a, **k: pytest.fail("no network in --config-only"))
    clean_env.setenv("APP_ENV", "staging")
    clean_env.setenv("GEMINI_API_KEY", "AIzaSECRETVALUE")
    clean_env.setenv("PADDLE_ENVIRONMENT", "sandbox")
    clean_env.setenv("PADDLE_PRICE_ID_STARTER", "pri_01m2gvtqa1h6ecyq45nt61wkk8")      # a LIVE id
    clean_env.setenv("SENTRY_ENVIRONMENT", "staging")
    assert vi.main(["--config-only"]) == 2
    out = capsys.readouterr().out
    assert "AIzaSECRETVALUE" not in out
    rows = {r["setting"]: r for r in vi.validate_configuration()}
    assert rows["GEMINI_API_KEY"]["state"] == "set" and rows["GEMINI_API_KEY"]["problem"] is None
    assert "LIVE" in rows["PADDLE_PRICE_ID_STARTER"]["problem"]
    assert rows["MFA_ENCRYPTION_KEY"]["problem"] and rows["APP_ENV"]["problem"] is None
    assert rows["SENTRY_ENVIRONMENT"]["problem"] is None


def test_config_only_follows_the_railway_proxy_and_database_rules(clean_env):
    clean_env.setenv("APP_ENV", "staging")
    clean_env.setenv("DATABASE_URL", "postgresql://u:secretpw@shuttle.proxy.rlwy.net:4123/railway")
    rows = {r["setting"]: r for r in vi.validate_configuration()}
    assert rows["FORWARDED_ALLOW_IPS"]["problem"] is None             # unset is right on Railway
    assert "private" in rows["DATABASE_URL"]["problem"] and "secretpw" not in str(rows)
    clean_env.setenv("FORWARDED_ALLOW_IPS", "*")
    clean_env.setenv("DATABASE_URL", "postgresql://u:pw@postgres.railway.internal:5432/railway")
    rows = {r["setting"]: r for r in vi.validate_configuration()}
    assert rows["FORWARDED_ALLOW_IPS"]["problem"] and rows["DATABASE_URL"]["problem"] is None


def test_config_only_refuses_production(clean_env):
    clean_env.setenv("APP_ENV", "production")
    with pytest.raises(SystemExit, match="production"):
        vi.main(["--config-only"])


def test_resend_defaults_to_resends_test_inbox(clean_env, monkeypatch):
    clean_env.setenv("RESEND_API_KEY", "re_secret")
    clean_env.setenv("EMAIL_FROM", "Jantar <noreply@staging.example>")
    sent = {}
    import app.email_client as ec
    monkeypatch.setattr(ec, "send_email", lambda **kw: sent.update(kw) or "msg_1")
    result = vi.check_resend()
    assert sent["to_email"] == vi.RESEND_TEST_INBOX and result["status"] == vi.REAL   # MOCKED rule only
    assert "re_secret" not in str(result) and vi.RESEND_TEST_INBOX not in str(result)


def test_sentry_bad_dsn_fails_without_printing_it(clean_env):
    clean_env.setenv("SENTRY_DSN", "not-a-dsn-secretish")
    clean_env.setenv("SENTRY_ENVIRONMENT", "staging")
    result = vi.check_sentry()
    assert result["status"] == vi.FAILED and "secretish" not in str(result)


def test_a_crashing_check_is_reported_not_hidden(clean_env, monkeypatch):
    monkeypatch.setitem(vi.CHECKS, "gemini", lambda: 1 / 0)
    results = vi.run(only={"gemini"})
    assert results[0]["status"] == vi.FAILED and "ZeroDivisionError" in results[0]["detail"]


def test_cli_exit_code_is_nonzero_unless_everything_passed(clean_env, capsys):
    assert vi.main([]) == 2
    assert "NOT CONFIGURED" in capsys.readouterr().out
