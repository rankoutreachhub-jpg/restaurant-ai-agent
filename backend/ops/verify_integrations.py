#!/usr/bin/env python3
"""
Staging integration verification (Receptionist Task 19).

Makes ONE small, real call to each external service with the credentials
already in this process's environment (the staging configuration), using
synthetic data only, and reports an exact status per integration:

  REAL TEST PASSED        the live service accepted a real request
  SANDBOX TEST PASSED     Paddle's SANDBOX accepted a real request
  FAILED                  configured, but the service refused or errored
  BLOCKED — OWNER ACTION REQUIRED
                          something only the owner can provide is missing
                          (the exact item is named)
  NOT CONFIGURED          none of the integration's settings are present

A mocked test never produces a PASSED status: this tool only reports what a
real service answered.

Safety:
  * Refuses to run with APP_ENV=production.
  * Paddle: sandbox only. Refuses unless PADDLE_ENVIRONMENT=sandbox and the
    key is a sandbox key; read-only (looks up the configured price ids).
    Never creates a checkout, transaction or charge.
  * Email: sends to Resend's own test inbox (delivered@resend.dev) unless
    INTEGRATION_TEST_EMAIL_TO names an owner-approved address. Never a
    customer.
  * WhatsApp: a read-only lookup of the configured sender number; a test
    message is sent only with --send-whatsapp AND INTEGRATION_TEST_WHATSAPP_TO
    (the owner's own test number). Never a customer.
  * Gemini: one synthetic prompt. Turnstile: one siteverify with a dummy
    token (proves the secret is valid without solving a challenge). Sentry:
    one synthetic message event.
  * Never prints a credential, token or recipient address — only setting
    names, HTTP status codes and service error codes.

Usage (on a machine that has the STAGING environment variables):
  python ops/verify_integrations.py --config-only          # no network calls
  python ops/verify_integrations.py [--only gemini,resend,...] [--send-whatsapp] [--json]
Exit code 0 only when every selected integration passed.
"""

import argparse
import json
import os
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

REAL = "REAL TEST PASSED"
SANDBOX = "SANDBOX TEST PASSED"
FAILED = "FAILED"
BLOCKED = "BLOCKED — OWNER ACTION REQUIRED"
NOT_CONFIGURED = "NOT CONFIGURED"
TIMEOUT = 20.0

RESEND_TEST_INBOX = "delivered@resend.dev"
PADDLE_SANDBOX_API = "https://sandbox-api.paddle.com"
TURNSTILE_VERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"
# Cloudflare's published dummy secrets always answer the same way: they prove nothing.
TURNSTILE_TEST_SECRETS = {"1x0000000000000000000000000000000AA", "2x0000000000000000000000000000000AA",
                          "3x0000000000000000000000000000000AA"}
GRAPH_API = "https://graph.facebook.com"


def _env(name):
    return os.environ.get(name, "").strip()


def _result(name, status, detail, owner_action=None):
    out = {"integration": name, "status": status, "detail": detail}
    if owner_action:
        out["owner_action"] = owner_action
    return out


def _missing(names):
    return [n for n in names if not _env(n)]


def _not_configured_or_blocked(name, required, action):
    missing = _missing(required)
    if len(missing) == len(required):
        return _result(name, NOT_CONFIGURED, f"None of {', '.join(required)} are set.", action)
    return _result(name, BLOCKED, f"Missing: {', '.join(missing)}.", action)


def check_gemini():
    required = ["GEMINI_API_KEY"]
    action = "Set GEMINI_API_KEY (a staging Google AI Studio key) in the staging environment, then re-run."
    if _missing(required):
        return _not_configured_or_blocked("Gemini", required, action)
    from app import llm
    from app.config import GEMINI_MODEL_NAME
    try:
        response = llm.client.models.generate_content(
            model=GEMINI_MODEL_NAME,
            contents="Integration check for a test restaurant. Reply with the single word OK.")
    except Exception as error:      # the SDK's error carries a code, never the key
        return _result("Gemini", FAILED, f"Gemini call failed: {type(error).__name__}.", action)
    text = (getattr(response, "text", "") or "").strip()
    if not text:
        return _result("Gemini", FAILED, "Gemini answered with no text.")
    return _result("Gemini", REAL, f"Model {GEMINI_MODEL_NAME} answered ({len(text)} characters).")


def check_resend():
    required = ["RESEND_API_KEY", "EMAIL_FROM"]
    action = ("Set RESEND_API_KEY and EMAIL_FROM (an address on a domain verified in Resend) in staging. "
              "Optional: INTEGRATION_TEST_EMAIL_TO = an inbox you own; otherwise Resend's test inbox is used.")
    if _missing(required):
        return _not_configured_or_blocked("Resend", required, action)
    from app.email_client import EmailSendError, send_email
    recipient = _env("INTEGRATION_TEST_EMAIL_TO") or RESEND_TEST_INBOX
    try:
        message_id = send_email(to_email=recipient, subject="Jantar AI staging integration check",
                                text="Synthetic staging check. No action needed.",
                                log_label="integration_check",
                                idempotency_key=f"integration-check-{uuid.uuid4().hex}")
    except EmailSendError as error:
        return _result("Resend", FAILED, f"Resend refused the send ({getattr(error, 'code', 'error')}).", action)
    which = "Resend test inbox" if recipient == RESEND_TEST_INBOX else "owner-approved test inbox"
    return _result("Resend", REAL, f"Resend accepted the email to the {which}"
                   + (" (message id returned)." if message_id else "."))


def check_whatsapp(send_message=False):
    required = ["WHATSAPP_ACCESS_TOKEN", "WHATSAPP_APP_SECRET", "WHATSAPP_VERIFY_TOKEN",
                "INTEGRATION_TEST_WHATSAPP_PHONE_NUMBER_ID"]
    action = ("Set WHATSAPP_ACCESS_TOKEN, WHATSAPP_APP_SECRET and WHATSAPP_VERIFY_TOKEN in the staging backend, "
              "and INTEGRATION_TEST_WHATSAPP_PHONE_NUMBER_ID (the Meta TEST number's phone_number_id) where you "
              "run this checker. For a message test also set INTEGRATION_TEST_WHATSAPP_TO = your own phone, "
              "added as a test recipient in Meta, and run with --send-whatsapp.")
    if _missing(required):
        return _not_configured_or_blocked("WhatsApp", required, action)
    import hashlib
    import hmac
    from app.config import WHATSAPP_API_VERSION
    phone_id = _env("INTEGRATION_TEST_WHATSAPP_PHONE_NUMBER_ID")
    token = _env("WHATSAPP_ACCESS_TOKEN")
    headers = {"Authorization": f"Bearer {token}"}
    # appsecret_proof makes Meta check WHATSAPP_APP_SECRET too: a wrong secret is refused.
    proof = hmac.new(_env("WHATSAPP_APP_SECRET").encode(), token.encode(), hashlib.sha256).hexdigest()
    try:
        r = httpx.get(f"{GRAPH_API}/{WHATSAPP_API_VERSION}/{phone_id}", headers=headers,
                      params={"fields": "verified_name,quality_rating", "appsecret_proof": proof}, timeout=TIMEOUT)
    except httpx.HTTPError as error:
        return _result("WhatsApp", FAILED, f"Graph API unreachable ({type(error).__name__}).")
    if r.status_code != 200:
        return _result("WhatsApp", FAILED, f"Graph API refused the sender lookup (HTTP {r.status_code}); the "
                       "access token, app secret or phone number id is wrong.", action)
    if not send_message:
        return _result("WhatsApp", BLOCKED, "Access token, app secret and number verified by a read-only lookup; "
                       "no message was sent, so delivery is untested.", action)
    recipient = _env("INTEGRATION_TEST_WHATSAPP_TO")
    if not recipient:
        return _result("WhatsApp", BLOCKED, "Sender verified; INTEGRATION_TEST_WHATSAPP_TO is not set.", action)
    from app.whatsapp_client import WhatsAppSendError, send_text_message
    try:
        send_text_message(phone_id, recipient, "Jantar AI staging integration check (synthetic).")
    except WhatsAppSendError:
        return _result("WhatsApp", FAILED, "Meta refused the test message.", action)
    return _result("WhatsApp", REAL, "Sender verified and a test message was accepted for the owner's test number.")


def check_paddle():
    required = ["PADDLE_SANDBOX_API_KEY", "PADDLE_WEBHOOK_SECRET", "PADDLE_CHECKOUT_TOKEN_SECRET"]
    action = ("In the Paddle SANDBOX dashboard create a server API key (prices: read) and a notification "
              "destination for the staging webhook URL. Staging backend: PADDLE_ENVIRONMENT=sandbox, "
              "PADDLE_WEBHOOK_SECRET, PADDLE_CHECKOUT_TOKEN_SECRET and PADDLE_PRICE_ID_STARTER/_GROWTH/_PRO "
              "(sandbox prices). Checker only: PADDLE_SANDBOX_API_KEY.")
    if _env("PADDLE_ENVIRONMENT").lower() != "sandbox":
        if not any(_env(n) for n in required):
            return _result("Paddle (sandbox)", NOT_CONFIGURED, "PADDLE_ENVIRONMENT is not sandbox and no sandbox "
                           "credentials are set.", action)
        return _result("Paddle (sandbox)", BLOCKED, "Refused: PADDLE_ENVIRONMENT is not 'sandbox'. This check "
                       "never touches live Paddle.", action)
    if _missing(required):
        return _not_configured_or_blocked("Paddle (sandbox)", required, action)
    key = _env("PADDLE_SANDBOX_API_KEY")
    if not key.startswith("pdl_sdbx_"):
        return _result("Paddle (sandbox)", BLOCKED, "Refused: PADDLE_SANDBOX_API_KEY is not a sandbox key.", action)
    from app.config import PADDLE_CONFIG_PROBLEMS, PADDLE_PRICE_IDS
    if PADDLE_CONFIG_PROBLEMS or not PADDLE_PRICE_IDS:
        return _result("Paddle (sandbox)", BLOCKED, "Sandbox price ids are missing or invalid: "
                       + "; ".join(PADDLE_CONFIG_PROBLEMS or ["none configured"]), action)
    headers = {"Authorization": f"Bearer {key}"}
    for plan, price_id in sorted(PADDLE_PRICE_IDS.items()):
        try:
            r = httpx.get(f"{PADDLE_SANDBOX_API}/prices/{price_id}", headers=headers, timeout=TIMEOUT)
        except httpx.HTTPError as error:
            return _result("Paddle (sandbox)", FAILED, f"Sandbox API unreachable ({type(error).__name__}).")
        if r.status_code != 200:
            return _result("Paddle (sandbox)", FAILED, f"Sandbox API refused the {plan} price (HTTP "
                           f"{r.status_code}).", action)
        if (r.json().get("data") or {}).get("status") != "active":
            return _result("Paddle (sandbox)", FAILED, f"The {plan} sandbox price is not active.", action)
    return _result("Paddle (sandbox)", SANDBOX, f"All {len(PADDLE_PRICE_IDS)} configured prices exist and are "
                   "active in the Paddle sandbox. (Webhook delivery needs a deployed staging URL.)")


def check_turnstile():
    required = ["TURNSTILE_SITE_KEY", "TURNSTILE_SECRET_KEY"]
    action = "Create a Turnstile widget for the staging hostname in Cloudflare and set both keys in staging."
    if _missing(required):
        return _not_configured_or_blocked("Turnstile", required, action)
    secret = _env("TURNSTILE_SECRET_KEY")
    if secret in TURNSTILE_TEST_SECRETS:
        return _result("Turnstile", BLOCKED, "Cloudflare's published dummy secret is configured: it proves "
                       "nothing about a real widget.", action)
    try:
        r = httpx.post(TURNSTILE_VERIFY_URL, data={"secret": secret, "response": "integration-check-dummy-token"},
                       timeout=TIMEOUT)
        body = r.json()
    except (httpx.HTTPError, ValueError) as error:
        return _result("Turnstile", FAILED, f"siteverify unreachable ({type(error).__name__}).")
    codes = body.get("error-codes") or []
    if "invalid-input-secret" in codes or "missing-input-secret" in codes:
        return _result("Turnstile", FAILED, "Cloudflare rejected the secret key.", action)
    if "invalid-input-response" in codes and body.get("success") is False:
        return _result("Turnstile", REAL, "Cloudflare accepted the secret and correctly rejected a dummy token.")
    return _result("Turnstile", FAILED, f"Unexpected siteverify answer (codes: {', '.join(codes) or 'none'}).")


def check_sentry():
    required = ["SENTRY_DSN"]
    action = "Create a Sentry project for staging and set SENTRY_DSN (and SENTRY_ENVIRONMENT=staging) in staging."
    if _missing(required):
        return _not_configured_or_blocked("Sentry", required, action)
    environment = _env("SENTRY_ENVIRONMENT") or "production"      # the app's own default
    if environment == "production":
        return _result("Sentry", BLOCKED, "SENTRY_ENVIRONMENT is unset or 'production', so staging errors would "
                       "be filed as production. Set SENTRY_ENVIRONMENT=staging.", action)
    dsn = urlparse(_env("SENTRY_DSN"))
    project = dsn.path.strip("/").split("/")[-1]
    if not (dsn.scheme in ("https", "http") and dsn.username and dsn.hostname and project):
        return _result("Sentry", FAILED, "SENTRY_DSN is not a valid DSN.", action)
    event_id = uuid.uuid4().hex
    now = datetime.now(timezone.utc).isoformat()
    event = {"event_id": event_id, "timestamp": now, "level": "info", "platform": "python",
             "environment": environment,
             "message": {"formatted": "Jantar AI staging integration check (synthetic)"}}
    envelope = "\n".join([json.dumps({"event_id": event_id, "sent_at": now}),
                          json.dumps({"type": "event"}), json.dumps(event)])
    port = f":{dsn.port}" if dsn.port else ""
    url = f"{dsn.scheme}://{dsn.hostname}{port}/api/{project}/envelope/"
    auth = f"Sentry sentry_version=7, sentry_client=jantar-integration-check/1.0, sentry_key={dsn.username}"
    try:
        r = httpx.post(url, content=envelope.encode(), timeout=TIMEOUT,
                       headers={"X-Sentry-Auth": auth, "Content-Type": "application/x-sentry-envelope"})
    except httpx.HTTPError as error:
        return _result("Sentry", FAILED, f"Sentry unreachable ({type(error).__name__}).")
    if r.status_code != 200:
        return _result("Sentry", FAILED, f"Sentry refused the event (HTTP {r.status_code}).", action)
    return _result("Sentry", REAL, "Sentry accepted a synthetic event (look for 'staging integration check').")


def _status_of(name):
    return "set" if _env(name) else "MISSING"


def validate_configuration():
    """Non-secret checks only, with no network call: which settings are
    present (never their values) and whether the app's own deployment rules
    accept them. Returns a list of {"setting", "state", "problem"}."""
    from app import config
    rows = []

    def row(name, problem=None, secret=True):
        state = _status_of(name)
        if state == "MISSING" and problem is None:
            state = "not set"                  # optional, or the app's default applies
        if not secret and _env(name):
            state = f"set ({_env(name)})"
        rows.append({"setting": name, "state": state, "problem": problem})

    app_env = _env("APP_ENV").lower()
    row("APP_ENV", None if app_env == "staging" else "must be 'staging' on the staging backend", secret=False)
    url = _env("DATABASE_URL")
    db_problem = None
    if not url.startswith(("postgresql://", "postgres://", "postgresql+psycopg2://")):
        db_problem = "must be ${{Postgres.DATABASE_URL}} (the staging PostgreSQL service reference)"
    elif config._database_host(url).endswith(".rlwy.net"):
        db_problem = "a public Railway proxy address: use the private ${{Postgres.DATABASE_URL}} reference"
    row("DATABASE_URL", db_problem)
    for name in ("ADMIN_API_KEY", "ACTIVATION_TOKEN_SECRET", "MFA_ENCRYPTION_KEY"):
        row(name, None if len(_env(name)) >= config.MIN_DEPLOYED_SECRET_LENGTH
            else f"needs {config.MIN_DEPLOYED_SECRET_LENGTH}+ random characters")
    row("ADMIN_API_KEY_BREAK_GLASS", "must be unset" if _env("ADMIN_API_KEY_BREAK_GLASS") else None, secret=False)
    front = _env("FRONTEND_BASE_URL")
    row("FRONTEND_BASE_URL", None if front == "https://staging.jantarai.com"
        else "should be https://staging.jantarai.com", secret=False)
    row("ALLOWED_ORIGINS", None if "https://staging.jantarai.com" in _env("ALLOWED_ORIGINS")
        else "should include https://staging.jantarai.com", secret=False)
    # Railway publishes no stable proxy addresses: leave both unset there (.env.example).
    row("FORWARDED_ALLOW_IPS", "never '*'" if _env("FORWARDED_ALLOW_IPS") == "*" else None, secret=False)
    row("TRUSTED_PROXY_CIDRS", None, secret=False)
    row("GEMINI_API_KEY", None if _env("GEMINI_API_KEY").startswith("AIza") else "a Google AI Studio key (AIza...)")
    row("GEMINI_MODEL_NAME", None, secret=False)
    row("RESEND_API_KEY", None if _env("RESEND_API_KEY").startswith("re_") else "a Resend API key (re_...)")
    row("EMAIL_FROM", None if "@" in _env("EMAIL_FROM") else "an address on a domain verified in Resend",
        secret=False)
    row("WHATSAPP_ACCESS_TOKEN", None if _env("WHATSAPP_ACCESS_TOKEN") else "Meta system-user token")
    row("WHATSAPP_APP_SECRET", None if _env("WHATSAPP_APP_SECRET") else "Meta app secret (signs webhooks)")
    row("WHATSAPP_VERIFY_TOKEN", None if _env("WHATSAPP_VERIFY_TOKEN") else "any random string; enter the same "
        "value in Meta's webhook settings")
    row("WHATSAPP_API_VERSION", None, secret=False)
    pe = _env("PADDLE_ENVIRONMENT").lower()
    row("PADDLE_ENVIRONMENT", None if pe == "sandbox" else "must be 'sandbox' on staging", secret=False)
    problems = config.resolve_paddle_price_ids(pe or "production", os.environ)[1] if pe == "sandbox" else []
    for plan in ("STARTER", "GROWTH", "PRO"):
        name = f"PADDLE_PRICE_ID_{plan}"
        mine = [p for p in problems if name in p or "must all be different" in p]
        row(name, "; ".join(mine) or (None if _env(name) else "sandbox price id (pri_...)"), secret=False)
    row("PADDLE_WEBHOOK_SECRET", None if _env("PADDLE_WEBHOOK_SECRET") else "sandbox notification secret")
    row("PADDLE_CHECKOUT_TOKEN_SECRET", None if len(_env("PADDLE_CHECKOUT_TOKEN_SECRET")) >= 32
        else "32+ random characters")
    sk = _env("PADDLE_SANDBOX_API_KEY")
    row("PADDLE_SANDBOX_API_KEY", None if sk.startswith("pdl_sdbx_") else "checker only: sandbox API key "
        "(pdl_sdbx_...)")
    ts = _env("TURNSTILE_SECRET_KEY")
    row("TURNSTILE_SITE_KEY", None if _env("TURNSTILE_SITE_KEY") else "Turnstile widget for the staging hostname",
        secret=False)
    row("TURNSTILE_SECRET_KEY", "Cloudflare dummy test secret" if ts in TURNSTILE_TEST_SECRETS
        else None if ts else "Turnstile widget secret")
    row("SENTRY_DSN", None if _env("SENTRY_DSN").startswith("https://") else "staging project DSN")
    row("SENTRY_ENVIRONMENT", None if _env("SENTRY_ENVIRONMENT") == "staging" else "must be 'staging'",
        secret=False)
    for name in ("INTEGRATION_TEST_WHATSAPP_PHONE_NUMBER_ID", "INTEGRATION_TEST_WHATSAPP_TO",
                 "INTEGRATION_TEST_EMAIL_TO"):
        row(name, None, secret=True)          # optional / checker-only; values never printed
    return rows


CHECKS = {"gemini": check_gemini, "resend": check_resend, "whatsapp": check_whatsapp, "paddle": check_paddle,
          "turnstile": check_turnstile, "sentry": check_sentry}


def run(only=None, send_whatsapp=False):
    if _env("APP_ENV").lower() == "production":
        raise SystemExit("Refused: APP_ENV=production. Run this against STAGING only.")
    results = []
    for name, check in CHECKS.items():
        if only and name not in only:
            continue
        try:
            results.append(check(send_whatsapp) if name == "whatsapp" else check())
        except Exception as error:      # never let one check's crash hide the others
            results.append(_result(name, FAILED, f"Check crashed: {type(error).__name__}."))
    return results


def main(argv=None):
    parser = argparse.ArgumentParser(description="Verify staging integrations with real, synthetic calls.")
    parser.add_argument("--only", help="Comma-separated subset: " + ",".join(CHECKS))
    parser.add_argument("--send-whatsapp", action="store_true",
                        help="Also send one test WhatsApp message to INTEGRATION_TEST_WHATSAPP_TO.")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--config-only", action="store_true",
                        help="Validate settings (presence and format) without contacting any service.")
    args = parser.parse_args(argv)
    if args.config_only:
        if _env("APP_ENV").lower() == "production":
            raise SystemExit("Refused: APP_ENV=production. Run this against STAGING only.")
        rows = validate_configuration()
        if args.json:
            print(json.dumps(rows, indent=2))
        else:
            for r in rows:
                print(f"{r['setting']:<44} {r['state']:<12} {r['problem'] or 'ok'}")
        return 0 if not any(r["problem"] for r in rows) else 2
    only = {s.strip() for s in args.only.split(",")} if args.only else None
    if only and only - set(CHECKS):
        parser.error(f"unknown integration(s): {', '.join(sorted(only - set(CHECKS)))}")
    results = run(only, args.send_whatsapp)
    if args.json:
        print(json.dumps(results, indent=2, ensure_ascii=False))
    else:
        for r in results:
            print(f"{r['integration']:<18} {r['status']}\n{'':<18} {r['detail']}")
            if r.get("owner_action") and r["status"] not in (REAL, SANDBOX):
                print(f"{'':<18} Owner action: {r['owner_action']}")
    return 0 if results and all(r["status"] in (REAL, SANDBOX) for r in results) else 2


if __name__ == "__main__":
    sys.exit(main())
