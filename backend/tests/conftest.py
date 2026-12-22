"""
Shared pytest fixtures.

Required environment variables are set here *before* the app package is
imported, since app/config.py reads them at import time. The database
and the log directory are each pointed at a fresh temporary location so
tests never touch a real backend/restaurant.db or backend/logs/, and
pre-existing env vars (a real .env file, or variables already set in
the shell) are left untouched via setdefault().
"""

import os
import tempfile
from pathlib import Path

os.environ.setdefault("GEMINI_API_KEY", "AIzaSyTEST0000000000000000000000000")
os.environ.setdefault("ADMIN_API_KEY", "test-admin-key-for-pytest-only")

# Stage 3 Step 6B (WhatsApp): a fixed, known-in-tests value for each —
# never a real Meta credential, exactly like GEMINI_API_KEY/ADMIN_API_KEY
# above. Tests that need a validly-signed webhook request compute the
# HMAC themselves using WHATSAPP_APP_SECRET (see tests/test_whatsapp_*.py).
os.environ.setdefault("WHATSAPP_VERIFY_TOKEN", "test-whatsapp-verify-token")
os.environ.setdefault("WHATSAPP_APP_SECRET", "test-whatsapp-app-secret-not-real")
os.environ.setdefault("WHATSAPP_ACCESS_TOKEN", "test-whatsapp-access-token-not-real")

# Jantar SaaS Phase 4 (Paddle webhook provisioning): same pattern as the
# WhatsApp secret above — a fixed, known-in-tests value, never a real
# Paddle credential. Tests that need a validly-signed webhook request
# compute the HMAC themselves using PADDLE_WEBHOOK_SECRET (see
# tests/test_paddle_webhooks.py).
os.environ.setdefault("PADDLE_WEBHOOK_SECRET", "test-paddle-webhook-secret-not-real")

# Same pattern again, for this platform's OWN checkout-authorization
# token signing secret (see app/paddle_checkout_tokens.py) — a SEPARATE
# fixed test value from PADDLE_WEBHOOK_SECRET above, mirroring how the
# two are kept separate in real deployments too.
os.environ.setdefault("PADDLE_CHECKOUT_TOKEN_SECRET", "test-paddle-checkout-token-secret-not-real")

# Jantar AI Phase 1 (signup/activation): fixed, known-in-tests values —
# never real secrets. Background jobs are off so tests drive the outbox
# sweep and cleanup explicitly and deterministically. Email sending is
# left UNconfigured (no RESEND_API_KEY) so no test can ever send a real
# email; tests that exercise sending stub app.email_client.httpx.post.
os.environ.setdefault("ACTIVATION_TOKEN_SECRET", "test-activation-token-secret-not-real-0000000000")
os.environ.setdefault("FRONTEND_BASE_URL", "https://frontend.test")
# Batch 1, S3: FRONTEND_BASE_URL must be one of the allowed credentialed
# origins, so the test configuration lists it alongside the usual local
# development origins (the defaults from app/config.py).
os.environ.setdefault(
    "ALLOWED_ORIGINS",
    "http://localhost:3000,http://127.0.0.1:3000,http://localhost:5500,http://127.0.0.1:5500,"
    "http://localhost:8000,http://127.0.0.1:8000,null,https://frontend.test",
)
# Receptionist Task 2: the public demo chat (POST /chat) serves only the
# explicitly designated demo restaurant. The test database seeds
# restaurant 1 as that demo restaurant; tests that need /chat for another
# restaurant designate it explicitly (monkeypatch config.DEMO_CHAT_RESTAURANT_ID).
os.environ.setdefault("DEMO_CHAT_RESTAURANT_ID", "1")
os.environ["BACKGROUND_JOBS_ENABLED"] = "false"

_db_fd, _db_path = tempfile.mkstemp(suffix=".db")
os.close(_db_fd)
os.environ["DATABASE_URL"] = f"sqlite:///{_db_path}"

os.environ["LOG_DIR"] = tempfile.mkdtemp(suffix="-logs")

# Build the test database's schema through Alembic — the same mechanism
# every other environment uses (see app/main.py) — rather than a
# separate create_all() path. This means the full test suite also
# verifies the migrations themselves apply cleanly, on every run.
from alembic import command
from alembic.config import Config

_alembic_ini = Path(__file__).resolve().parent.parent / "alembic.ini"
command.upgrade(Config(str(_alembic_ini)), "head")

import pytest
from fastapi.testclient import TestClient

from app import models
from app.database import SessionLocal
from app.main import app
from app.rate_limit import ALL_RATE_LIMITERS

ADMIN_API_KEY = os.environ["ADMIN_API_KEY"]


@pytest.fixture()
def client():
    """A TestClient with the app's startup (DB creation + seeding) run."""
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture()
def https_client():
    """Like `client`, but over https://, so the Secure session/CSRF
    cookies (Phase 1) are stored and sent back exactly as a browser on an
    HTTPS origin would. Each test gets its own cookie jar."""
    with TestClient(app, base_url="https://testserver") as test_client:
        yield test_client


@pytest.fixture()
def admin_headers():
    return {"X-Admin-API-Key": ADMIN_API_KEY}


@pytest.fixture()
def db(client):
    """
    A direct DB session for tests that call service-layer functions
    (e.g. app/booking.py) without going through the HTTP layer. Depends
    on `client` purely to ensure the schema exists and seed data has
    run first.
    """
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture()
def second_restaurant(client, admin_headers):
    """
    A second, fully independent restaurant (id != 1) for cross-tenant
    authorization tests (Stage 3 Step 3). Created through the real
    /admin/platform/restaurants endpoint with the superadmin key, then
    given opening hours through the real POST .../opening-hours endpoint
    (Stage 3 Step 4) — no direct DB insert needed any more. Returns the
    new restaurant's id.
    """
    response = client.post(
        "/admin/platform/restaurants",
        json={
            "name": "The Anchor",
            "address": "1 Quay Street, Bristol, BS1 4EF",
            "phone": "0117 000 0000",
            "email": "hello@theanchor-bristol.co.uk",
            "seating_capacity": 30,
        },
        headers=admin_headers,
    )
    assert response.status_code == 201
    restaurant_id = response.json()["restaurant"]["id"]

    hours_response = client.post(
        f"/admin/restaurant/{restaurant_id}/opening-hours",
        json={
            "days": [
                {"day_of_week": day, "open_time": "12:00", "close_time": "22:00", "is_closed": False}
                for day in [
                    "Monday", "Tuesday", "Wednesday", "Thursday",
                    "Friday", "Saturday", "Sunday",
                ]
            ]
        },
        headers=admin_headers,
    )
    assert hours_response.status_code == 201

    return restaurant_id


@pytest.fixture()
def scoped_admin_key(client, admin_headers, db):
    """
    Factory fixture: scoped_admin_key(restaurant_ids) creates a real
    restaurant-scoped admin user via /admin/platform/admin-users (using
    the superadmin key) and returns (admin_user_id, headers) using the
    key actually issued by the API — not a hand-constructed one.

    Jantar SaaS Phase 3: max_admin_users is now enforced per restaurant
    (see app/subscription_enforcement.py), and this test database
    persists for the whole pytest session (see the module-level
    DATABASE_URL setup above) — dozens of independent tests across many
    files each call this fixture for restaurant 1, which is seeded on
    Starter (max_admin_users=1). This fixture's contract has always been
    "hand me A valid scoped admin key for these restaurants" for THIS
    test, never "and keep every previous test's admin alive too" — no
    test relies on a prior test's scoped admin still existing — so it
    revokes any pre-existing admin access to the requested restaurants
    first, keeping each restaurant's live admin count bounded to what
    THIS test itself creates, regardless of how many other tests used
    this same fixture earlier in the session.
    """
    def _make(restaurant_ids, label="test scoped admin"):
        for restaurant_id in restaurant_ids:
            db.query(models.AdminRestaurantAccess).filter(
                models.AdminRestaurantAccess.restaurant_id == restaurant_id
            ).delete()
        db.commit()

        response = client.post(
            "/admin/platform/admin-users",
            json={"label": label, "restaurant_ids": restaurant_ids},
            headers=admin_headers,
        )
        assert response.status_code == 201
        body = response.json()
        return body["id"], {"X-Admin-API-Key": body["api_key"]}

    return _make


@pytest.fixture(autouse=True)
def _reset_rate_limits():
    """
    The rate limiters are module-level singletons shared by every test,
    and starlette's TestClient always reports the same fake client IP
    ("testclient"), so without this, hits from one test would count
    against the next one. Reset before every test for isolation.
    """
    for limiter in ALL_RATE_LIMITERS:
        limiter.reset()
    yield


# Receptionist Task 8: hard guarantee that no test can reach the real email
# provider. Several flows now send more than one email (customer
# confirmation + staff notification); a test that configures email and fakes
# only one of them must never let the other go out for real. Any request to
# Resend that a test has not faked itself (tests that do, patch
# email_client.httpx.post AFTER this fixture, so theirs wins) fails like an
# unreachable network — which email_client already turns into an
# EmailSendError — and is counted in the terminal summary. Every other httpx
# request (e.g. to a local test server) passes straight through.
BLOCKED_REAL_EMAIL_ATTEMPTS = []


@pytest.fixture(autouse=True)
def _no_real_email_provider_calls(monkeypatch):
    import httpx
    from app import email_client

    real_post = httpx.post

    def guarded_post(url, *args, **kwargs):
        if str(url).startswith(email_client.RESEND_API_URL):
            BLOCKED_REAL_EMAIL_ATTEMPTS.append(os.environ.get("PYTEST_CURRENT_TEST", "?").split(" ")[0])
            raise httpx.ConnectError("Real email provider calls are blocked in tests")
        return real_post(url, *args, **kwargs)

    monkeypatch.setattr(httpx, "post", guarded_post)
    yield


def pytest_terminal_summary(terminalreporter):
    terminalreporter.write_line(
        f"Real email provider calls blocked during tests: {len(BLOCKED_REAL_EMAIL_ATTEMPTS)} "
        "(none were sent)"
    )
    for test_id in sorted(set(BLOCKED_REAL_EMAIL_ATTEMPTS)):
        terminalreporter.write_line(f"  blocked in: {test_id}")


@pytest.fixture()
def whatsapp_number(client, admin_headers):
    """
    Factory fixture: whatsapp_number(restaurant_id, phone_number_id, ...)
    maps a restaurant to a WhatsApp phone_number_id via the real
    /admin/platform/restaurants/{id}/whatsapp-number endpoint (using the
    superadmin key) — no direct DB insert needed.

    Jantar SaaS Phase 3: WhatsApp mapping is now gated by plan (Starter
    disallows it — see app/subscription_enforcement.py), but every
    restaurant this fixture is used with (restaurant 1, second_restaurant,
    etc.) is seeded/created on Starter by default. This fixture's own
    tests care about mapping/message-processing mechanics, not plan
    gating, so it upgrades the target restaurant to Growth (WhatsApp-
    enabled) first — the same way it would in real use once a restaurant
    actually subscribes to a WhatsApp-enabled plan. Tests that
    specifically exercise the Starter-blocks-WhatsApp behavior do NOT use
    this fixture (see tests/test_subscription_enforcement.py).
    """
    def _make(restaurant_id, phone_number_id="1000000000000000", display_phone_number="+15550001111"):
        plan_response = client.patch(
            f"/admin/platform/restaurants/{restaurant_id}/subscription",
            json={"plan_code": "growth"},
            headers=admin_headers,
        )
        assert plan_response.status_code == 200

        response = client.post(
            f"/admin/platform/restaurants/{restaurant_id}/whatsapp-number",
            json={"phone_number_id": phone_number_id, "display_phone_number": display_phone_number},
            headers=admin_headers,
        )
        assert response.status_code == 201
        return phone_number_id

    return _make


# --- Strict CI mode (PR #21 review fix M5) ---
# The browser (Playwright/Chromium) and PostgreSQL suites skip themselves
# when their prerequisites are missing, which is right on a developer
# laptop but would let CI go green without ever running them. With
# JANTAR_CI_FAIL_ON_SKIP=1 (set only in .github/workflows/ci.yml), any
# skip — at collection time or at test time — is reported as a failure.
_FAIL_ON_SKIP = os.environ.get("JANTAR_CI_FAIL_ON_SKIP") == "1"


def _fail_skip(report):
    report.outcome = "failed"
    report.longrepr = f"JANTAR_CI_FAIL_ON_SKIP=1 but this was skipped: {report.longrepr}"


@pytest.hookimpl(hookwrapper=True)
def pytest_make_collect_report(collector):
    outcome = yield
    report = outcome.get_result()
    if _FAIL_ON_SKIP and report.skipped:
        _fail_skip(report)


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    report = outcome.get_result()
    if _FAIL_ON_SKIP and report.skipped and not hasattr(report, "wasxfail"):
        _fail_skip(report)
