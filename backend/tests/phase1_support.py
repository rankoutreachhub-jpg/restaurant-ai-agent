"""
Shared helpers for the Phase 1 (signup / auth / outbox / RBAC) tests.

FakeResend replaces app.email_client.httpx.post. It never touches the
network, and it models ONLY Resend's documented Idempotency-Key
behaviour (https://resend.com/docs/dashboard/emails/idempotency-keys):
  - same key + identical payload  -> the original 200 result, and NO new
    dispatch;
  - same key + different payload  -> 409 invalid_idempotent_request;
  - no key                        -> every request is a new dispatch.
These tests therefore prove our code's behaviour GIVEN that documented
contract; they do not (and cannot) prove Resend itself honours it.

Scripted behaviours per call let a test simulate: success, a connection
failure before the request is sent, "provider accepted the email but our
client timed out waiting for the response", 5xx, 4xx, 429, and the 409
concurrent-request response.
"""

import hashlib
import hmac
import json
import re
import time
import uuid

import httpx

from app import config, email_client, models
from app.paddle_webhooks import PADDLE_PRICE_ID_TO_PLAN_CODE

PLAN_TO_PRICE = {plan: price for price, plan in PADDLE_PRICE_ID_TO_PLAN_CODE.items()}
_TOKEN_RE = re.compile(r"#token=([A-Za-z0-9_-]+)")
ORIGIN = "http://localhost:3000"


def unique_email(prefix="owner"):
    return f"{prefix}-{uuid.uuid4().hex[:12]}@example.com"


def configure_email(monkeypatch):
    monkeypatch.setattr(config, "RESEND_API_KEY", "re_test_not_real_0000000000")
    monkeypatch.setattr(config, "EMAIL_FROM", "noreply@example.test")


class FakeResend:
    def __init__(self, monkeypatch):
        self.calls = []          # every HTTP request that reached "Resend"
        self.dispatched = []     # emails Resend actually ACCEPTED as new sends
        self._by_key = {}        # idempotency key -> (payload_json, message_id)
        self.script = []         # per-call behaviours, consumed in order
        monkeypatch.setattr(email_client.httpx, "post", self._post)

    def _post(self, url, headers=None, json=None, timeout=None):
        headers = headers or {}
        key = headers.get("Idempotency-Key")
        self.calls.append({"key": key, "payload": json, "timeout": timeout})
        behaviour = self.script.pop(0) if self.script else "ok"
        request = httpx.Request("POST", url)

        if behaviour == "connect_fail":
            raise httpx.ConnectError("simulated connect failure", request=request)
        if behaviour in ("http_500", "http_422", "http_429"):
            return httpx.Response(int(behaviour[5:]), json={"name": "simulated"}, request=request)
        if behaviour == "concurrent_409":
            return httpx.Response(409, json={"name": "concurrent_idempotent_requests"}, request=request)

        payload_json = _canonical(json)
        if key is not None and key in self._by_key:
            original_payload, message_id = self._by_key[key]
            if original_payload != payload_json:
                return httpx.Response(409, json={"name": "invalid_idempotent_request"}, request=request)
            response = httpx.Response(200, json={"id": message_id}, request=request)
        else:
            message_id = f"msg_{uuid.uuid4().hex[:10]}"
            if key is not None:
                self._by_key[key] = (payload_json, message_id)
            self.dispatched.append({"key": key, "payload": json, "id": message_id})
            response = httpx.Response(200, json={"id": message_id}, request=request)

        if behaviour == "accept_then_timeout":
            raise httpx.ReadTimeout("simulated timeout after the provider accepted", request=request)
        return response

    def dispatched_to(self, email):
        return [d for d in self.dispatched if email in d["payload"]["to"]]

    def last_token_for(self, email, subject_contains):
        for d in reversed(self.dispatched):
            if email in d["payload"]["to"] and subject_contains in d["payload"]["subject"]:
                return _TOKEN_RE.search(d["payload"]["text"]).group(1)
        raise AssertionError(f"no '{subject_contains}' email dispatched to {email}")


def _canonical(payload):
    return json.dumps(payload, sort_keys=True)


def sign_paddle(raw_body: bytes) -> str:
    ts = str(int(time.time()))
    digest = hmac.new(
        config.PADDLE_WEBHOOK_SECRET.encode("utf-8"), ts.encode("utf-8") + b":" + raw_body, hashlib.sha256
    ).hexdigest()
    return f"ts={ts};h1={digest}"


def post_paddle(client, payload):
    raw = json.dumps(payload).encode("utf-8")
    return client.post("/webhooks/paddle", content=raw, headers={"Paddle-Signature": sign_paddle(raw)})


def subscription_created(checkout_token, *, price_id, subscription_id=None, status="active",
                         event_id=None, occurred_at="2026-12-17T12:00:00.000000Z"):
    return {
        "event_id": event_id or f"evt_{uuid.uuid4().hex}",
        "event_type": "subscription.created",
        "occurred_at": occurred_at,
        "data": {
            "id": subscription_id or f"sub_{uuid.uuid4().hex[:16]}",
            "customer_id": f"ctm_{uuid.uuid4().hex[:12]}",
            "status": status,
            "items": [{"price": {"id": price_id}, "quantity": 1}] if price_id else [],
            "custom_data": {"checkout_token": checkout_token} if checkout_token else {},
        },
    }


def signup(client, email, *, name="Test Bistro", plan="growth"):
    return client.post(
        "/signup/restaurants",
        json={"restaurant_name": name, "owner_email": email, "plan_code": plan},
        headers={"Origin": ORIGIN},
    )


def verify(client, fake, email):
    token = fake.last_token_for(email, "Confirm your email")
    response = client.post("/signup/verify-email/confirm", json={"token": token}, headers={"Origin": ORIGIN})
    assert response.status_code == 200, response.text
    return response.json()


def start_checkout(client, verified, plan="growth"):
    response = client.post(
        f"/signup/{verified['restaurant_id']}/start-checkout",
        json={"continuation_token": verified["continuation_token"], "plan_code": plan},
        headers={"Origin": ORIGIN},
    )
    assert response.status_code == 200, response.text
    return response.json()


def pay(client, checkout, **kwargs):
    response = post_paddle(client, subscription_created(checkout["checkout_token"], price_id=checkout["price_id"], **kwargs))
    assert response.status_code == 200
    return response


def signup_until_paid(client, fake, email, plan="growth", **pay_kwargs):
    assert signup(client, email, plan=plan).status_code == 202
    verified = verify(client, fake, email)
    checkout = start_checkout(client, verified, plan)
    pay(client, checkout, **pay_kwargs)
    return verified["restaurant_id"]


def pending_signup_for(db, restaurant_id):
    db.expire_all()
    return db.query(models.PendingSignup).filter(models.PendingSignup.restaurant_id == restaurant_id).one()


def activate(client, token, password, confirm=None):
    return client.post(
        "/signup/activate",
        json={"token": token, "password": password, "password_confirm": password if confirm is None else confirm},
        headers={"Origin": ORIGIN},
    )


def login(client, email, password):
    return client.post("/auth/login", json={"email": email, "password": password}, headers={"Origin": ORIGIN})


def create_password_user(db, email, password, *, restaurant_roles=(), platform_role=None, is_active=True):
    """Direct DB fixture setup for RBAC/tenant tests (not an API path)."""
    from app.admin_keys import generate_key
    from app.password_hashing import hash_password
    from app.signup_tokens import utcnow

    _, key_id, key_hash = generate_key()
    user = models.AdminUser(
        key_id=key_id, key_hash=key_hash, label=email, email=email,
        password_hash=hash_password(password), password_updated_at=utcnow(),
        platform_role=platform_role, is_active=is_active,
    )
    db.add(user)
    db.flush()
    for restaurant_id, role in restaurant_roles:
        db.add(models.AdminRestaurantAccess(admin_user_id=user.id, restaurant_id=restaurant_id, role=role))
    db.commit()
    return user.id
