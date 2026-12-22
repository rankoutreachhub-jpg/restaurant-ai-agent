"""
Paddle webhook signature verification and event processing (Jantar SaaS
Phase 4 — subscription provisioning; see app/routers/paddle.py for the
POST /webhooks/paddle endpoint that calls into this module, and
app/models.py:PaddleWebhookEvent/Subscription/SubscriptionEvent for the
underlying schema).

THE RESTAURANT-ASSOCIATION MODEL (read this before changing resolution
logic below):
This codebase has no customer-account model and no self-signup flow, so
a webhook notification has no INHERENTLY reliable way to name which
restaurant (if any) it belongs to — an email-address match would be a
GUESS (the checkout email need not match a restaurant's own contact
email), and this module deliberately never guesses. See
_resolve_restaurant_id below for the only three links it will ever trust:
  1. This Paddle subscription id is already linked to a restaurant's
     Subscription row (a later lifecycle event for a subscription this
     module itself linked before via link #2 or #3, at some earlier point).
  2. (Self-service signup, review fix H1.) data.custom_data.
     signup_reference matches the stored hash of a random reference that
     one specific PendingSignup issued at email verification — honoured
     only while that restaurant's subscription is not yet linked to a
     different Paddle subscription. It does not expire, so a webhook Paddle
     delivers late still associates.
  3. The notification's data.custom_data.checkout_token verifies (see
     app/paddle_checkout_tokens.py:verify_checkout_token) — a short-
     lived token this platform's OWN backend issued via
     POST /admin/restaurant/{id}/checkout-session, only after the
     requesting admin had already passed the existing admin
     authentication AND restaurant-scoping checks
     (get_current_admin + require_restaurant_access). Only once the
     signature and expiry check out is the restaurant_id EMBEDDED
     INSIDE the verified token trusted.
A bare, unsigned data.custom_data.restaurant_id is deliberately NEVER
trusted, on its own, under any circumstance — a Paddle client-side
token is public by design (see frontend/pricing.html), so nothing stops
anyone from calling Paddle's own Checkout SDK directly with our public
token and an arbitrary, attacker-chosen custom_data; trusting an
unsigned restaurant_id straight out of that would let anyone activate
or modify ANY restaurant's subscription by guessing its (small,
sequential) id. This was flagged and closed as part of the approved
authenticated-checkout-association plan — see
app/paddle_checkout_tokens.py's own docstring for the full reasoning.
Anything that resolves to none of the links above is durably logged
(PaddleWebhookEvent, restaurant_id=NULL) and otherwise ignored: no
restaurant is guessed, no account or restaurant is auto-created. This
correctly covers a checkout started from the still-public, still-
unauthenticated frontend/pricing.html (see that page — it never sends
any custom_data at all), which is expected to remain unassociated and
reconciled manually, exactly as before this module gained link #2.

IDEMPOTENCY AND ORDERING:
Every notification Paddle delivers carries a unique event_id — Paddle
retries on anything but a 2xx response, so the SAME event_id can arrive
more than once. process_paddle_webhook_event checks
PaddleWebhookEvent.event_id first and no-ops (still returning success)
on a repeat. Paddle also does not guarantee delivery ORDER, so before
applying a state change this module compares the incoming notification's
occurred_at against the latest occurred_at of a previously APPLIED
notification for the same Paddle subscription id, and skips applying
(while still recording receipt) anything older — see
_is_stale_for_subscription.
"""

import hashlib
import hmac
import re
import time
import json
import logging
from datetime import datetime
from typing import Optional

from sqlalchemy.orm import Session

from . import config, models
from .account_provisioning import queue_activation_for_restaurant
from .paddle_checkout_tokens import issued_restaurant_ignoring_expiry, verify_checkout_token
from .plans import PlanCode
from .signup_tokens import hash_token, normalize_presented_token

logger = logging.getLogger(__name__)

# The configured Paddle monthly price ids for this backend's Paddle
# environment (app/config.py: the three real, live prices by default;
# the sandbox account's own prices when PADDLE_ENVIRONMENT=sandbox)
# mapped to this platform's own plan codes. Deliberately the only price
# ids this module will ever map — an id not in this dict (including a
# live price id seen by a sandbox backend, or vice versa) is logged,
# never guessed at (see _map_price_id_to_plan_code).
PADDLE_PRICE_ID_TO_PLAN_CODE: dict[str, PlanCode] = {
    price_id: plan for plan, price_id in config.PADDLE_PRICE_IDS.items()
}

# Paddle's own subscription-status vocabulary (Paddle Billing API) mapped
# to this platform's existing status vocabulary (see
# app/subscriptions.py:SUBSCRIPTION_STATUSES). "paused" has no clean
# equivalent here (Paddle pauses a subscription while keeping it
# billable-later, unlike a hard cancellation) — treated as "past_due"
# (blocks new AI service, same as a real payment problem) rather than
# invented as a new status value this codebase doesn't otherwise know.
PADDLE_STATUS_TO_SUBSCRIPTION_STATUS: dict[str, str] = {
    "active": "active",
    "trialing": "trialing",
    "past_due": "past_due",
    "paused": "past_due",
    "canceled": "canceled",
}

# The event types this module knows how to apply a subscription state
# change for. Anything else Paddle might send (e.g. transaction.created,
# subscription.paused) is durably logged like any other event (see
# process_paddle_webhook_event) but never applied.
_SUBSCRIPTION_LIFECYCLE_EVENT_TYPES = frozenset({
    "subscription.created", "subscription.updated",
    "subscription.canceled", "subscription.past_due",
})
_HANDLED_EVENT_TYPES = _SUBSCRIPTION_LIFECYCLE_EVENT_TYPES | {"transaction.completed"}


def verify_paddle_signature(raw_body: bytes, signature_header: str) -> bool:
    """
    Constant-time verification of Paddle's "Paddle-Signature" header
    (format: "ts=<unix timestamp>;h1=<hex HMAC-SHA256>") against the RAW
    request body, exactly mirroring app/routers/whatsapp.py's existing
    X-Hub-Signature-256 check in spirit: fails closed (an unset
    PADDLE_WEBHOOK_SECRET means every POST is rejected, never accidentally
    accepted), computed over the raw bytes actually received (never a
    re-serialized JSON object), checked before anything else touches the
    payload.

    Per Paddle's documented scheme, the signed string is
    "{ts}:{raw_body}" (a literal colon between the timestamp and the raw
    request body), HMAC-SHA256'd with the webhook destination's signing
    secret.
    """
    if not config.PADDLE_WEBHOOK_SECRET:
        return False
    parsed = _parse_signature_header(signature_header)
    if parsed is None:
        return False
    ts, candidates = parsed

    signed_payload = ts.encode("ascii") + b":" + raw_body
    expected = hmac.new(
        config.PADDLE_WEBHOOK_SECRET.encode("utf-8"), signed_payload, hashlib.sha256
    ).hexdigest()
    # Paddle may send more than one h1 (e.g. while a secret is rotated);
    # any one matching is enough. Every candidate is compared in constant
    # time, without stopping early.
    matched = False
    for candidate in candidates:
        matched |= hmac.compare_digest(expected, candidate)
    if not matched:
        return False
    # Hardening Batch 2, B2-3: the signature itself must be fresh. Paddle
    # signs every delivery attempt at send time, so a late or retried EVENT
    # still arrives with a fresh signature; only a captured-and-replayed
    # request carries an old one. This checks the signature timestamp
    # (ts), never the event's occurred_at, and event_id de-duplication
    # still makes any replay inside the window a no-op. One symmetric
    # boundary: accepted only when |now - ts| <= the tolerance.
    skew = time.time() - int(ts)
    if abs(skew) > PADDLE_SIGNATURE_TOLERANCE_SECONDS:
        logger.warning(
            "Paddle webhook signature timestamp outside the %ss tolerance (now - ts = %.1fs)",
            PADDLE_SIGNATURE_TOLERANCE_SECONDS, skew,
        )
        return False
    return True


# Hardening Batch 2, B2-2: a malformed header is an authentication failure
# (401), never an exception (500). Only plain ASCII "key=value" parts are
# accepted, exactly one ts, and h1 values that are 64 hex characters.
_MAX_SIGNATURE_HEADER_LENGTH = 1024
# Signature timestamp tolerance (B2-3): Paddle's documented default — its
# SDKs reject a signature more than 5 s from the current time, in either
# direction (https://developer.paddle.com/webhooks/about/signature-verification/).
# The server clock must therefore be NTP-synchronised (verify this on the
# hosting platform; a drifting clock makes every webhook fail with 401).
PADDLE_SIGNATURE_TOLERANCE_SECONDS = 5
_MAX_H1_VALUES = 4
_HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_TS_RE = re.compile(r"^[0-9]{1,12}$")


def _parse_signature_header(signature_header):
    """Returns (ts, [h1, ...]) with h1 values lower-cased, or None."""
    if not isinstance(signature_header, str) or not signature_header:
        return None
    if len(signature_header) > _MAX_SIGNATURE_HEADER_LENGTH or not signature_header.isascii():
        return None
    ts_values, h1_values = [], []
    for item in signature_header.split(";"):
        if not item.strip():
            continue  # tolerate a stray/trailing ";"
        key, sep, value = item.partition("=")
        if not sep:
            return None
        key, value = key.strip(), value.strip()
        if key == "ts":
            ts_values.append(value)
        elif key == "h1":
            h1_values.append(value)
        # Unknown keys (future signature schemes) are ignored.
    if len(ts_values) != 1 or not _TS_RE.match(ts_values[0]):
        return None
    if not h1_values or len(h1_values) > _MAX_H1_VALUES:
        return None
    if not all(_HEX64_RE.match(h) for h in h1_values):
        return None
    return ts_values[0], [h.lower() for h in h1_values]


def _parse_paddle_timestamp(value: Optional[str]) -> Optional[datetime]:
    """Paddle timestamps are ISO 8601, e.g. "2026-09-17T12:00:00.000000Z".
    Returns None (never raises) on anything unparseable, so a malformed
    or missing timestamp degrades gracefully rather than rejecting an
    otherwise-valid webhook."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).replace(tzinfo=None)
    except (ValueError, TypeError):
        return None


def _extract_price_id(data: dict) -> Optional[str]:
    """The first line item's price id, from either a subscription object
    or a transaction object — both shapes nest it the same way
    (data.items[0].price.id). This platform only ever has one plan per
    subscription, so the first item is authoritative."""
    items = data.get("items") or []
    if not items:
        return None
    price = (items[0] or {}).get("price") or {}
    return price.get("id")


def _map_price_id_to_plan_code(price_id: Optional[str]) -> Optional[PlanCode]:
    if not price_id:
        return None
    return PADDLE_PRICE_ID_TO_PLAN_CODE.get(price_id)


def _extract_current_period_end(data: dict) -> Optional[datetime]:
    current_billing_period = data.get("current_billing_period") or {}
    return (
        _parse_paddle_timestamp(current_billing_period.get("ends_at"))
        or _parse_paddle_timestamp(data.get("next_billed_at"))
    )


def _resolve_restaurant_id(db: Session, data: dict, provider_subscription_id: Optional[str]) -> Optional[int]:
    """
    The ONLY three deterministic links this module ever trusts — see this
    module's docstring for why an email or name match is never
    attempted, and why a bare custom_data.restaurant_id is never one of
    them. Returns None (never guesses, never creates a restaurant) when
    neither applies.
    """
    if provider_subscription_id:
        existing = (
            db.query(models.Subscription)
            .filter(models.Subscription.provider_subscription_id == provider_subscription_id)
            .first()
        )
        if existing:
            return existing.restaurant_id

    custom_data = data.get("custom_data") or {}

    # Review fix H1 — self-service signup reference. A random, unguessable
    # per-signup value (only its hash is stored) that does not expire, so
    # a webhook delivered late still finds its signup. Tenant-safe by
    # construction: it resolves only to the ONE pending signup that issued
    # it, and only while that restaurant's subscription is not already
    # linked to a DIFFERENT Paddle subscription — so a leaked or replayed
    # reference can never re-point an established restaurant.
    signup_reference = custom_data.get("signup_reference")
    if isinstance(signup_reference, str):
        reference = normalize_presented_token(signup_reference)
        if reference is not None:
            signup = (
                db.query(models.PendingSignup)
                .filter(models.PendingSignup.checkout_reference_hash == hash_token(reference))
                .first()
            )
            if signup is not None:
                subscription = (
                    db.query(models.Subscription)
                    .filter(models.Subscription.restaurant_id == signup.restaurant_id)
                    .first()
                )
                if subscription is not None and subscription.provider_subscription_id in (None, provider_subscription_id):
                    return signup.restaurant_id

    checkout_token = custom_data.get("checkout_token")
    if not checkout_token or not isinstance(checkout_token, str):
        return None

    restaurant_id = verify_checkout_token(checkout_token)
    if restaurant_id is None:
        return None

    restaurant = db.query(models.Restaurant).filter(models.Restaurant.id == restaurant_id).first()
    return restaurant.id if restaurant else None


def _is_stale_for_subscription(db: Session, provider_subscription_id: str, occurred_at: Optional[datetime]) -> bool:
    """True if a PREVIOUSLY APPLIED notification for this same Paddle
    subscription is already newer than this one — Paddle does not
    guarantee delivery order. A notification with no parseable
    occurred_at is never treated as stale (nothing to compare against),
    matching _parse_paddle_timestamp's graceful-degradation stance."""
    if occurred_at is None:
        return False
    latest_applied = (
        db.query(models.PaddleWebhookEvent.occurred_at)
        .filter(
            models.PaddleWebhookEvent.provider_subscription_id == provider_subscription_id,
            models.PaddleWebhookEvent.applied.is_(True),
            models.PaddleWebhookEvent.occurred_at.isnot(None),
        )
        .order_by(models.PaddleWebhookEvent.occurred_at.desc())
        .first()
    )
    return bool(latest_applied and latest_applied[0] > occurred_at)


def process_paddle_webhook_event(db: Session, payload: dict) -> dict:
    """
    Processes one already signature-verified Paddle webhook notification.
    Always returns a small result dict describing what happened (never
    raises for a business-logic outcome — an unknown price id, an
    unresolvable restaurant, and a stale/duplicate event are all
    NORMAL, expected outcomes that still get a 200 back to Paddle, so it
    never retries something retrying can't fix). The caller
    (app/routers/paddle.py) only needs to translate signature/JSON
    failures into an HTTP error status — everything past that point is
    "received", by design.

    result["outcome"] is one of:
      "duplicate"            — this event_id was already processed.
      "stale"                — a newer notification for this Paddle
                                subscription was already applied; this
                                one was recorded but not applied.
      "unassociated"         — recorded, but no restaurant could be
                                determined (see this module's docstring).
      "applied"              — the matched restaurant's Subscription row
                                (and a SubscriptionEvent) were updated.
      "ignored_event_type"   — a well-formed, signature-valid Paddle
                                event this module does not act on (only
                                the 5 required event types are handled;
                                anything else is logged and ignored).
    """
    event_id = payload.get("event_id")
    event_type = payload.get("event_type")
    occurred_at = _parse_paddle_timestamp(payload.get("occurred_at"))
    data = payload.get("data") or {}

    if not event_id or not event_type:
        logger.warning("Paddle webhook rejected: missing event_id or event_type")
        return {"outcome": "invalid", "event_type": event_type}

    if db.query(models.PaddleWebhookEvent).filter(models.PaddleWebhookEvent.event_id == event_id).first():
        logger.info("Paddle webhook duplicate ignored (event_id=%s event_type=%s)", event_id, event_type)
        return {"outcome": "duplicate", "event_type": event_type}

    if event_type not in _HANDLED_EVENT_TYPES:
        db.add(models.PaddleWebhookEvent(
            event_id=event_id, event_type=event_type, occurred_at=occurred_at,
            provider_subscription_id=data.get("id") or data.get("subscription_id"),
            restaurant_id=None, applied=False, payload=json.dumps(payload),
        ))
        db.commit()
        logger.info("Paddle webhook received for unhandled event_type=%s (event_id=%s)", event_type, event_id)
        return {"outcome": "ignored_event_type", "event_type": event_type}

    provider_subscription_id = (
        data.get("id") if event_type in _SUBSCRIPTION_LIFECYCLE_EVENT_TYPES else data.get("subscription_id")
    )

    if provider_subscription_id and _is_stale_for_subscription(db, provider_subscription_id, occurred_at):
        db.add(models.PaddleWebhookEvent(
            event_id=event_id, event_type=event_type, occurred_at=occurred_at,
            provider_subscription_id=provider_subscription_id,
            restaurant_id=None, applied=False, payload=json.dumps(payload),
        ))
        db.commit()
        logger.info(
            "Paddle webhook stale/out-of-order, not applied (event_id=%s event_type=%s subscription_id=%s)",
            event_id, event_type, provider_subscription_id,
        )
        return {"outcome": "stale", "event_type": event_type}

    restaurant_id = _resolve_restaurant_id(db, data, provider_subscription_id)

    if restaurant_id is None:
        db.add(models.PaddleWebhookEvent(
            event_id=event_id, event_type=event_type, occurred_at=occurred_at,
            provider_subscription_id=provider_subscription_id,
            restaurant_id=None, applied=False, payload=json.dumps(payload),
        ))
        db.commit()
        logger.warning(
            "Paddle webhook could not be associated with any restaurant "
            "(event_id=%s event_type=%s subscription_id=%s) -- see "
            "app/paddle_webhooks.py module docstring for the remaining "
            "association requirement.",
            event_id, event_type, provider_subscription_id,
        )
        return {"outcome": "unassociated", "event_type": event_type}

    subscription = (
        db.query(models.Subscription)
        .filter(models.Subscription.restaurant_id == restaurant_id)
        .first()
    )
    if subscription is None:
        # Should not happen (every restaurant has exactly one Subscription
        # row from creation — see app/subscriptions.py), but never invent
        # one here; that stays this module's one job it will not do
        # silently (see the module docstring's "no restaurant is
        # auto-created" stance, which extends to not auto-creating a
        # Subscription row via an unexpected path either).
        db.add(models.PaddleWebhookEvent(
            event_id=event_id, event_type=event_type, occurred_at=occurred_at,
            provider_subscription_id=provider_subscription_id,
            restaurant_id=restaurant_id, applied=False, payload=json.dumps(payload),
        ))
        db.commit()
        logger.error(
            "Paddle webhook resolved restaurant_id=%s but it has no Subscription row (event_id=%s)",
            restaurant_id, event_id,
        )
        return {"outcome": "unassociated", "event_type": event_type}

    return _apply_to_subscription(
        db, subscription, restaurant_id=restaurant_id, event_id=event_id, event_type=event_type,
        occurred_at=occurred_at, data=data, payload=payload,
        provider_subscription_id=provider_subscription_id,
    )


def _apply_to_subscription(
    db: Session,
    subscription: models.Subscription,
    *,
    restaurant_id: int,
    event_id: str,
    event_type: str,
    occurred_at: Optional[datetime],
    data: dict,
    payload: dict,
    provider_subscription_id: Optional[str],
    event_row: Optional[models.PaddleWebhookEvent] = None,
) -> dict:
    """Applies one verified, associated, non-stale event to the
    restaurant's Subscription. Shared verbatim by live webhook processing
    and by super-admin reconciliation of an unassociated event, so both
    follow exactly the same plan-mapping, pending-activation and audit
    rules."""
    old_plan_code = subscription.plan_code
    old_status = subscription.status

    price_id = _extract_price_id(data)
    plan_code = _map_price_id_to_plan_code(price_id)
    unknown_price_id = bool(price_id) and plan_code is None
    if plan_code is not None:
        subscription.plan_code = plan_code

    paddle_status = data.get("status")
    mapped_status = PADDLE_STATUS_TO_SUBSCRIPTION_STATUS.get(paddle_status) if paddle_status else None
    unknown_status = bool(paddle_status) and mapped_status is None
    if mapped_status is not None:
        subscription.status = mapped_status
    elif event_type == "transaction.completed" and subscription.status not in ("active", "trialing"):
        # A completed transaction for a subscription with no explicit
        # status field of its own (Paddle transactions don't carry a
        # subscription status) is itself evidence of successful payment.
        subscription.status = "active"

    # Jantar AI Phase 1 (self-service signup): a "pending" subscription is
    # only activated by an event whose VERIFIED price id maps to a known
    # plan. The plan the customer picked at signup is display-only and is
    # never payment evidence; an event with no mappable price leaves the
    # signup pending (recorded below) until one that does arrives.
    activation_blocked_unmapped_price = (
        old_status == "pending" and subscription.status in ("active", "trialing") and plan_code is None
    )
    if activation_blocked_unmapped_price:
        subscription.status = "pending"
    activation_queued_for = None
    if old_status == "pending" and subscription.status in ("active", "trialing"):
        # Queued in THIS transaction, so a committed activation can never
        # exist without its activation email being durably queued.
        activation_queued_for = queue_activation_for_restaurant(db, restaurant_id)

    subscription.billing_provider = "paddle"
    if data.get("customer_id"):
        subscription.provider_customer_id = data["customer_id"]
    if provider_subscription_id:
        subscription.provider_subscription_id = provider_subscription_id
    if price_id:
        subscription.provider_price_id = price_id
    period_end = _extract_current_period_end(data)
    if period_end is not None:
        subscription.current_period_end = period_end

    db.add(models.SubscriptionEvent(
        restaurant_id=restaurant_id,
        event_type=f"paddle_{event_type}",
        payload=json.dumps({
            "event_id": event_id,
            "old_plan_code": old_plan_code,
            "new_plan_code": subscription.plan_code,
            "old_status": old_status,
            "new_status": subscription.status,
            "provider_subscription_id": provider_subscription_id,
            "provider_price_id": price_id,
        }),
    ))

    if unknown_price_id:
        db.add(models.SubscriptionEvent(
            restaurant_id=restaurant_id,
            event_type="paddle_unknown_price_id",
            payload=json.dumps({"event_id": event_id, "price_id": price_id}),
        ))
        logger.warning("Paddle webhook has unmapped price_id=%s (event_id=%s) -- plan_code left unchanged", price_id, event_id)

    if unknown_status:
        db.add(models.SubscriptionEvent(
            restaurant_id=restaurant_id,
            event_type="paddle_unknown_status",
            payload=json.dumps({"event_id": event_id, "status": paddle_status}),
        ))
        logger.warning("Paddle webhook has unmapped status=%s (event_id=%s) -- status left unchanged", paddle_status, event_id)

    if activation_blocked_unmapped_price:
        db.add(models.SubscriptionEvent(
            restaurant_id=restaurant_id,
            event_type="paddle_pending_activation_blocked_unmapped_price",
            payload=json.dumps({"event_id": event_id, "price_id": price_id}),
        ))
        logger.warning(
            "Pending signup NOT activated: event has no mappable price id (event_id=%s restaurant_id=%s)",
            event_id, restaurant_id,
        )

    if event_row is None:
        db.add(models.PaddleWebhookEvent(
            event_id=event_id, event_type=event_type, occurred_at=occurred_at,
            provider_subscription_id=provider_subscription_id,
            restaurant_id=restaurant_id, applied=True, payload=json.dumps(payload),
        ))
    else:
        # Reconciliation of a previously unassociated, already-recorded
        # event: the SAME row is completed — never a second row, so the
        # event_id dedupe guarantee is untouched.
        event_row.restaurant_id = restaurant_id
        event_row.provider_subscription_id = provider_subscription_id
        event_row.applied = True
    db.commit()
    db.refresh(subscription)

    logger.info(
        "Paddle webhook applied (event_id=%s event_type=%s restaurant_id=%s plan_code=%s status=%s)",
        event_id, event_type, restaurant_id, subscription.plan_code, subscription.status,
    )
    return {
        "outcome": "applied",
        "event_type": event_type,
        "restaurant_id": restaurant_id,
        "old_status": old_status,
        "new_status": subscription.status,
        "activation_queued_for": activation_queued_for,
    }


# ---------------------------------------------------------------------------
# Review fix H2 — recovering paid-but-unassociated events
# ---------------------------------------------------------------------------

def restaurant_indicated_by_event(db: Session, payload: dict) -> Optional[int]:
    """The restaurant an event's OWN custom_data cryptographically points
    at — via a signup reference's stored hash, or a checkout token whose
    signature verifies (expiry ignored; see
    paddle_checkout_tokens.issued_restaurant_ignoring_expiry). Never a
    bare restaurant_id, never a guess. Used only for cleanup protection
    and super-admin reconciliation, never for live association."""
    data = payload.get("data") if isinstance(payload, dict) else None
    custom_data = data.get("custom_data") if isinstance(data, dict) else None
    if not isinstance(custom_data, dict):
        return None  # malformed stored payloads must never break cleanup
    reference = normalize_presented_token(custom_data.get("signup_reference"))
    if reference is not None:
        signup = (
            db.query(models.PendingSignup)
            .filter(models.PendingSignup.checkout_reference_hash == hash_token(reference))
            .first()
        )
        if signup is not None:
            return signup.restaurant_id
    checkout_token = custom_data.get("checkout_token")
    if isinstance(checkout_token, str):
        restaurant_id = issued_restaurant_ignoring_expiry(checkout_token)
        if restaurant_id is not None and db.query(models.Restaurant).filter(models.Restaurant.id == restaurant_id).first():
            return restaurant_id
    return None


def event_payload(event_row: models.PaddleWebhookEvent) -> dict:
    try:
        payload = json.loads(event_row.payload or "{}")
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}


def unassociated_events_indicating(db: Session, restaurant_id: int) -> list:
    """Recorded-but-unassociated, handled-type Paddle events whose own
    custom_data points at this restaurant (see restaurant_indicated_by_event)."""
    rows = (
        db.query(models.PaddleWebhookEvent)
        .filter(
            models.PaddleWebhookEvent.restaurant_id.is_(None),
            models.PaddleWebhookEvent.applied.is_(False),
            models.PaddleWebhookEvent.event_type.in_(_HANDLED_EVENT_TYPES),
        )
        .all()
    )
    return [r for r in rows if restaurant_indicated_by_event(db, event_payload(r)) == restaurant_id]


def reconcile_unassociated_event(db: Session, event_row: models.PaddleWebhookEvent) -> dict:
    """Applies a previously recorded, unassociated event to the restaurant
    its OWN custom_data cryptographically indicates, through exactly the
    same rules as a live webhook (_apply_to_subscription). The signature
    was verified when the event was first received; dedupe is preserved
    because the existing row is completed rather than a new one added;
    stale-event protection is re-checked. A super admin can trigger this,
    but cannot choose the target restaurant."""
    if event_row.applied or event_row.restaurant_id is not None:
        return {"outcome": "already_associated"}
    if event_row.event_type not in _HANDLED_EVENT_TYPES:
        return {"outcome": "not_applicable"}
    payload = event_payload(event_row)
    restaurant_id = restaurant_indicated_by_event(db, payload)
    if restaurant_id is None:
        return {"outcome": "no_cryptographic_link"}
    subscription = db.query(models.Subscription).filter(models.Subscription.restaurant_id == restaurant_id).first()
    if subscription is None:
        return {"outcome": "no_subscription"}
    provider_subscription_id = event_row.provider_subscription_id
    if subscription.provider_subscription_id not in (None, provider_subscription_id):
        return {"outcome": "restaurant_linked_to_other_subscription", "restaurant_id": restaurant_id}
    if provider_subscription_id and _is_stale_for_subscription(db, provider_subscription_id, event_row.occurred_at):
        return {"outcome": "stale", "restaurant_id": restaurant_id}
    result = _apply_to_subscription(
        db, subscription, restaurant_id=restaurant_id, event_id=event_row.event_id,
        event_type=event_row.event_type, occurred_at=event_row.occurred_at,
        data=payload.get("data") or {}, payload=payload,
        provider_subscription_id=provider_subscription_id, event_row=event_row,
    )
    result["outcome"] = "reconciled"
    return result
