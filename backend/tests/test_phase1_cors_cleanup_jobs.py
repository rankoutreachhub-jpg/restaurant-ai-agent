"""
Phase 1: credentialed CORS layer (app/auth_cors.py), abandoned-signup
cleanup safety (app/signup_cleanup.py), and the in-process background
loop's resilience (app/background_jobs.py).
"""

import asyncio
from datetime import datetime, timedelta

import pytest

from app import background_jobs, config, models
from app.database import SessionLocal
from app.signup_cleanup import cleanup_abandoned_signups
from app.signup_tokens import generate_token

ALLOWED = "http://localhost:3000"
EVIL = "https://evil.example"


# --- Credentialed CORS ---

def _preflight(client, path, origin, headers="content-type,x-csrf-token"):
    return client.options(path, headers={
        "Origin": origin, "Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": headers,
    })


@pytest.mark.parametrize("path", ["/auth/login", "/signup/restaurants", "/admin/restaurant/1"])
def test_credentialed_preflight_for_an_allowed_origin(client, path):
    response = _preflight(client, path, ALLOWED)
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == ALLOWED
    assert response.headers["access-control-allow-credentials"] == "true"
    assert "x-csrf-token" in response.headers["access-control-allow-headers"].lower()
    assert "origin" in response.headers["vary"].lower()


@pytest.mark.parametrize("path", ["/auth/login", "/signup/restaurants", "/admin/restaurant/1"])
def test_preflight_from_a_forged_origin_is_rejected(client, path):
    response = _preflight(client, path, EVIL)
    assert response.status_code == 400
    assert "access-control-allow-origin" not in response.headers
    assert "access-control-allow-credentials" not in response.headers


def test_null_origin_never_gets_credentials(client):
    preflight = _preflight(client, "/admin/restaurant/1", "null")
    assert "access-control-allow-credentials" not in preflight.headers
    real = client.get("/admin/restaurant/1", headers={"Origin": "null", "X-Admin-API-Key": "x"})
    assert "access-control-allow-credentials" not in real.headers


def test_actual_request_from_allowed_origin_gets_credentialed_headers(client, admin_headers):
    response = client.get("/admin/restaurant/1", headers={**admin_headers, "Origin": ALLOWED})
    assert response.headers["access-control-allow-origin"] == ALLOWED
    assert response.headers["access-control-allow-credentials"] == "true"


def test_actual_request_from_forged_origin_gets_no_cors_headers(client, admin_headers):
    response = client.get("/admin/restaurant/1", headers={**admin_headers, "Origin": EVIL})
    assert "access-control-allow-origin" not in response.headers
    assert "access-control-allow-credentials" not in response.headers


def test_public_chat_cors_is_unchanged_and_never_credentialed(client):
    response = _preflight(client, "/chat", ALLOWED, headers="content-type")
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == ALLOWED
    assert "access-control-allow-credentials" not in response.headers


def test_widget_cors_invariant_is_unchanged(client):
    response = client.options("/widget/not-a-real-key/config", headers={
        "Origin": ALLOWED, "Access-Control-Request-Method": "GET"})
    assert "access-control-allow-credentials" not in response.headers


def test_credentialed_origin_list_is_explicit():
    assert "*" not in config.CREDENTIALED_ORIGINS
    assert "null" not in config.CREDENTIALED_ORIGINS
    safe = config._is_credential_safe_origin
    assert safe("https://jantarai.com")
    assert safe("http://localhost:5500")
    assert not safe("http://jantarai.com")
    assert not safe("null")
    assert not safe("*")
    assert not safe("https://jantarai.com/path")


def test_signup_post_from_forged_origin_is_rejected(client):
    response = client.post("/signup/restaurants", headers={"Origin": EVIL},
                           json={"restaurant_name": "x", "owner_email": "x@example.com", "plan_code": "starter"})
    assert response.status_code == 403


# --- Abandoned-signup cleanup ---

NOW = datetime(2027, 1, 30, 12, 0, 0)
OLD = NOW - timedelta(days=8)
RECENT = NOW - timedelta(days=6)


def _signup_row(db, *, created_at=OLD, verified=False, sub_status="pending", provider_sub=None,
                activation_status="not_needed", activated=False):
    restaurant = models.Restaurant(name="Abandoned?", address="", phone="", email="o@example.com")
    db.add(restaurant)
    db.flush()
    db.add(models.Subscription(restaurant_id=restaurant.id, plan_code="starter", status=sub_status,
                               provider_subscription_id=provider_sub,
                               billing_provider="paddle" if provider_sub else None))
    db.add(models.WidgetConfig(restaurant_id=restaurant.id, widget_key=f"wk_{restaurant.id}_{created_at.timestamp()}", is_active=False))
    _, vh = generate_token()
    row = models.PendingSignup(
        restaurant_id=restaurant.id, owner_email=f"cleanup-{restaurant.id}@example.com",
        email_verification_token_hash=vh, email_verification_expires_at=created_at + timedelta(days=1),
        email_verified_at=created_at if verified else None, created_at=created_at,
        activation_status=activation_status, activated_at=created_at if activated else None,
    )
    db.add(row)
    db.commit()
    return restaurant.id


def _exists(db, restaurant_id):
    db.expire_all()
    return db.query(models.Restaurant).filter_by(id=restaurant_id).first() is not None


def test_cleanup_deletes_only_pristine_abandoned_signups(db):
    abandoned_unverified = _signup_row(db)
    abandoned_verified_unpaid = _signup_row(db, verified=True)
    too_recent = _signup_row(db, created_at=RECENT)
    cleanup_abandoned_signups(now=NOW, session_factory=SessionLocal)
    assert not _exists(db, abandoned_unverified)
    assert not _exists(db, abandoned_verified_unpaid)
    assert _exists(db, too_recent)
    audit = db.query(models.AuditEvent).filter_by(
        action="signup.abandoned_signup_deleted", restaurant_id=abandoned_unverified).one()
    assert audit.actor_type == "system"


@pytest.mark.parametrize("kwargs", [
    {"activated": True, "sub_status": "active", "activation_status": "sent"},
    {"sub_status": "active"},
    {"provider_sub": "sub_paddle_linked_but_pending"},
    {"activation_status": "queued"},
    {"activation_status": "uncertain"},
])
def test_cleanup_never_deletes_activated_paid_or_paddle_linked(db, kwargs):
    restaurant_id = _signup_row(db, **kwargs)
    cleanup_abandoned_signups(now=NOW, session_factory=SessionLocal)
    assert _exists(db, restaurant_id)


def test_cleanup_never_deletes_payment_records_or_customer_data(db):
    with_webhook = _signup_row(db)
    db.add(models.PaddleWebhookEvent(event_id=f"evt_cleanup_{with_webhook}", event_type="transaction.completed",
                                     restaurant_id=with_webhook, applied=False))
    with_sub_event = _signup_row(db)
    db.add(models.SubscriptionEvent(restaurant_id=with_sub_event, event_type="x"))
    with_menu = _signup_row(db)
    db.add(models.MenuItem(restaurant_id=with_menu, category="c", name="n", price=1))
    with_grant = _signup_row(db)
    _, key_id, key_hash = __import__("app.admin_keys", fromlist=["generate_key"]).generate_key()
    user = models.AdminUser(key_id=key_id, key_hash=key_hash, label="x")
    db.add(user)
    db.flush()
    db.add(models.AdminRestaurantAccess(admin_user_id=user.id, restaurant_id=with_grant))
    db.commit()
    result = cleanup_abandoned_signups(now=NOW, session_factory=SessionLocal)
    for restaurant_id in (with_webhook, with_sub_event, with_menu, with_grant):
        assert _exists(db, restaurant_id)
    assert result.get("skipped_payment_records_exist", 0) >= 2


def test_cleanup_never_touches_platform_onboarded_restaurants(db):
    before = db.query(models.Restaurant).filter_by(id=1).one()
    cleanup_abandoned_signups(now=NOW + timedelta(days=3650), session_factory=SessionLocal)
    assert _exists(db, before.id)


# --- Background loop resilience ---

def test_background_loop_survives_exceptions_and_stops_promptly(monkeypatch):
    calls = {"sweep": 0, "cleanup": 0}

    def flaky_sweep():
        calls["sweep"] += 1
        if calls["sweep"] == 1:
            raise RuntimeError("simulated failure")
        return {}

    def cleanup():
        calls["cleanup"] += 1
        return {}

    monkeypatch.setattr(background_jobs, "run_activation_outbox_sweep", flaky_sweep)
    monkeypatch.setattr(background_jobs, "cleanup_abandoned_signups", cleanup)

    async def scenario():
        stop = asyncio.Event()
        task = asyncio.create_task(background_jobs.run_background_jobs(stop, interval_seconds=0.01))
        await asyncio.sleep(0.2)
        await background_jobs.stop_background_jobs(task, stop)
        return task

    task = asyncio.run(scenario())
    assert task.done()
    assert calls["sweep"] >= 3          # kept running after the first iteration raised
    assert calls["cleanup"] == 1        # hourly job ran once, not every iteration
