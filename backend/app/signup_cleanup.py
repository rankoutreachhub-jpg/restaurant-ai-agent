"""
Abandoned-signup cleanup (Phase 1). Retention: 7 days.

Deletes a never-paid signup's inert Restaurant (+ its Subscription,
WidgetConfig and PendingSignup bookkeeping) ONLY when every one of these
holds, each checked explicitly — never inferred from the others:

  - the PendingSignup was created more than 7 days ago and was never
    activated, and its activation was never even queued (queueing only
    happens after a verified payment);
  - the Subscription is still "pending" and has never been touched by a
    payment provider (no billing_provider, provider_customer_id or
    provider_subscription_id);
  - no PaddleWebhookEvent and no SubscriptionEvent references the
    restaurant (no payment record of any kind);
  - no AdminRestaurantAccess exists for it (no account was ever linked);
  - none of the customer-data tables has a single row for it (bookings,
    conversations, menu items, FAQs, opening hours, WhatsApp numbers,
    widget allowed origins);
  - (review fix H2) the signup never entered checkout — once a Paddle
    checkout has been started, money may have changed hands even if no
    webhook was ever associated, so the signup is kept for reconciliation
    and never auto-deleted;
  - (review fix H2) no recorded-but-UNASSOCIATED Paddle event points at
    the restaurant through its own signup reference or signed checkout
    token (see app/paddle_webhooks.py:unassociated_events_indicating) —
    a paid event that failed association is a payment record too.

So it can never delete an activated restaurant, a Paddle-linked
subscription, a payment record, or customer data. If any check fails the
signup is skipped and the reason counted — never partially deleted.

Race backstop: the Subscription delete is itself conditional on
status='pending' AND provider_subscription_id IS NULL. If a Paddle
webhook links the subscription concurrently, that delete affects 0 rows
and the whole deletion rolls back.

Each signup is deleted in its own transaction; an AuditEvent (which has
no foreign keys, so it outlives the deleted rows) records every deletion.
"""

import logging
from collections import Counter
from datetime import datetime, timedelta
from typing import Callable, Optional

from sqlalchemy import delete, exists, select
from sqlalchemy.orm import Session

from . import models
from .audit import ACTOR_SYSTEM, record_audit_event
from .database import SessionLocal
from .paddle_webhooks import unassociated_events_indicating
from .signup_tokens import utcnow

logger = logging.getLogger(__name__)

ABANDONED_SIGNUP_RETENTION = timedelta(days=7)

_CUSTOMER_DATA_TABLES = (
    models.Booking,
    models.Conversation,
    models.MenuItem,
    models.FAQ,
    models.OpeningHours,
    models.WhatsAppNumber,
)


def _has_rows(db: Session, model, restaurant_id: int) -> bool:
    return db.execute(select(exists().where(model.restaurant_id == restaurant_id))).scalar()


def _skip_reason(db: Session, signup: models.PendingSignup) -> Optional[str]:
    rid = signup.restaurant_id
    if signup.activated_at is not None or signup.activation_status != "not_needed":
        return "activation_started"
    if signup.checkout_started_at is not None:
        return "checkout_started_needs_reconciliation"
    if unassociated_events_indicating(db, rid):
        return "unassociated_payment_event"
    subscription = db.query(models.Subscription).filter(models.Subscription.restaurant_id == rid).first()
    if subscription is not None and (
        subscription.status != "pending"
        or subscription.billing_provider is not None
        or subscription.provider_customer_id is not None
        or subscription.provider_subscription_id is not None
    ):
        return "subscription_not_pristine_pending"
    if _has_rows(db, models.PaddleWebhookEvent, rid) or _has_rows(db, models.SubscriptionEvent, rid):
        return "payment_records_exist"
    if _has_rows(db, models.AdminRestaurantAccess, rid):
        return "account_linked"
    for model in _CUSTOMER_DATA_TABLES:
        if _has_rows(db, model, rid):
            return "customer_data_exists"
    widget_ids = select(models.WidgetConfig.id).where(models.WidgetConfig.restaurant_id == rid)
    if db.execute(select(exists().where(models.WidgetAllowedOrigin.widget_config_id.in_(widget_ids)))).scalar():
        return "customer_data_exists"
    return None


def _delete_one(db: Session, signup: models.PendingSignup) -> bool:
    rid = signup.restaurant_id
    sub_deleted = db.execute(
        delete(models.Subscription)
        .where(
            models.Subscription.restaurant_id == rid,
            models.Subscription.status == "pending",
            models.Subscription.provider_subscription_id.is_(None),
        )
        .execution_options(synchronize_session=False)
    ).rowcount
    sub_exists = db.execute(select(exists().where(models.Subscription.restaurant_id == rid))).scalar()
    if sub_exists or sub_deleted > 1:
        db.rollback()
        return False
    db.execute(delete(models.WidgetConfig).where(models.WidgetConfig.restaurant_id == rid)
               .execution_options(synchronize_session=False))
    db.execute(delete(models.PendingSignup).where(models.PendingSignup.id == signup.id)
               .execution_options(synchronize_session=False))
    db.execute(delete(models.Restaurant).where(models.Restaurant.id == rid)
               .execution_options(synchronize_session=False))
    record_audit_event(
        db, "signup.abandoned_signup_deleted", actor_type=ACTOR_SYSTEM, restaurant_id=rid,
        details={"pending_signup_id": signup.id, "created_at": signup.created_at},
    )
    db.commit()
    return True


def cleanup_abandoned_signups(
    now: Optional[datetime] = None,
    session_factory: Callable[[], Session] = SessionLocal,
) -> dict:
    now = now or utcnow()
    cutoff = now - ABANDONED_SIGNUP_RETENTION
    counts: Counter = Counter()
    db = session_factory()
    try:
        candidates = (
            db.query(models.PendingSignup)
            .filter(models.PendingSignup.created_at < cutoff, models.PendingSignup.activated_at.is_(None))
            .order_by(models.PendingSignup.id)
            .all()
        )
        for signup in candidates:
            reason = _skip_reason(db, signup)
            if reason is not None:
                counts[f"skipped_{reason}"] += 1
                continue
            try:
                counts["deleted" if _delete_one(db, signup) else "skipped_concurrent_change"] += 1
            except Exception:
                db.rollback()
                counts["error"] += 1
                logger.exception("Abandoned-signup cleanup failed (pending_signup_id=%s)", signup.id)
    finally:
        db.close()
    if counts:
        logger.info("Abandoned-signup cleanup finished (%s)", dict(counts))
    return dict(counts)
