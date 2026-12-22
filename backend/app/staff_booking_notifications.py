"""
Staff notification for new online bookings (Receptionist Task 8).

When a customer books through the website widget or the demo /chat, the
routers schedule send_staff_booking_notification_task AFTER the booking
has committed and the turn has been persisted — alongside (never instead
of) the customer's own confirmation email (app/booking_notifications.py).
It runs as a FastAPI background task and never raises, so a staff email
failure can never undo, fail or misreport a booking, and it never stops
the customer confirmation scheduled before it.

Recipients: verified staff of the booking's OWN restaurant whose role
holds bookings.manage (owner, manager, front desk) — the same verified-
recipient rules as the AI handoff alerts (app/staff_handoff.py): active,
password-activated restaurant users, never platform staff, API keys or
invented addresses. Addresses are de-duplicated; at most 5.

Duplicates: one notification per booking, ever.
  - a durable "booking.staff_notified" audit event (existing audit table,
    no migration) is checked before sending and written once at least
    one email was accepted by the provider;
  - every email carries a per-booking, per-recipient Idempotency-Key, so
    two attempts that race past that check are delivered once;
  - the routers schedule each booking id at most once per request.
Retry (Receptionist Task 9): bounded and in-process, per recipient —
  - only failures the email client marks retry-safe: EmailTransientError
    (connect failure, provider rate limit) and EmailUncertainError (timeout
    or 5xx after sending — retrying with the SAME Idempotency-Key is safe,
    because the provider returns the original result instead of sending
    twice; the same reasoning as the activation outbox);
  - never EmailPermanentError / EmailNotConfiguredError / anything else;
  - at most MAX_SEND_ATTEMPTS attempts, waiting RETRY_BACKOFF_SECONDS
    between them, and no retry starts once RETRY_BUDGET_SECONDS have
    passed for this notification (every recipient still gets a first try).
A notification that still fails is logged and left — the booking is
never affected, and it is not recorded as notified.

Content: restaurant, booking reference, customer name, date, time, party
size, the customer's phone and email (so staff can contact them), and the
channel. Free-text notes are NOT copied into email — staff are pointed to
the dashboard instead. Logs carry ids and counts only.
"""

import hashlib
import json
import logging
import time
from typing import List

from . import config, email_client, models
from .audit import ACTOR_SYSTEM, record_audit_event
from .database import SessionLocal
from .roles import BOOKINGS_MANAGE
from .staff_handoff import verified_staff_recipients

logger = logging.getLogger(__name__)

NOTIFIED_ACTION = "booking.staff_notified"
CHANNEL_LABELS = {"web": "website chat", "widget": "website widget", "whatsapp": "WhatsApp"}

MAX_SEND_ATTEMPTS = 3
RETRY_BACKOFF_SECONDS = (2.0, 5.0)        # wait before attempt 2, attempt 3
RETRY_BUDGET_SECONDS = 60.0
RETRYABLE_ERRORS = (email_client.EmailTransientError, email_client.EmailUncertainError)

# Indirection so tests can run the retry schedule without real waiting.
_sleep = time.sleep
_monotonic = time.monotonic


def booking_staff_recipients(db, restaurant_id: int) -> List[str]:
    """Verified owner/manager/front-desk emails of THIS restaurant, de-duplicated."""
    seen, unique = set(), []
    for email in verified_staff_recipients(db, restaurant_id, permission=BOOKINGS_MANAGE):
        key = email.strip().lower()
        if key and key not in seen:
            seen.add(key)
            unique.append(email)
    return unique


def _marker(booking_id: int) -> str:
    return json.dumps({"booking_id": booking_id}, sort_keys=True)


def already_notified(db, booking: models.Booking) -> bool:
    return (
        db.query(models.AuditEvent.id)
        .filter(
            models.AuditEvent.action == NOTIFIED_ACTION,
            models.AuditEvent.restaurant_id == booking.restaurant_id,
            models.AuditEvent.details == _marker(booking.id),
        )
        .first()
        is not None
    )


def notification_idempotency_key(booking: models.Booking, recipient: str) -> str:
    created = booking.created_at.isoformat() if booking.created_at else ""
    raw = f"{booking.id}|{booking.restaurant_id}|{created}|{recipient.strip().lower()}"
    return "staff-booking-" + hashlib.sha256(raw.encode()).hexdigest()[:48]


def _one_line(value) -> str:
    return " ".join(str(value or "").split())


def build_email(restaurant_name: str, booking: models.Booking, channel: str) -> tuple:
    when_date = booking.booking_date.isoformat()
    weekday = booking.booking_date.strftime("%A")
    when_time = booking.booking_time.isoformat(timespec="minutes")
    source = CHANNEL_LABELS.get(channel, "online")
    dashboard = f"{config.FRONTEND_BASE_URL}/admin.html" if config.FRONTEND_BASE_URL else "your Jantar dashboard"
    subject = f"New booking at {restaurant_name}: {when_date} {when_time}, party of {booking.party_size}"
    lines = [
        "Hi,",
        "",
        f"A new table booking has been made at {restaurant_name} through the {source}.",
        "",
        f"  Booking reference: #{booking.id}",
        f"  Customer: {_one_line(booking.customer_name)}",
        f"  Date: {when_date} ({weekday})",
        f"  Time: {when_time}",
        f"  Party size: {booking.party_size}",
        f"  Phone: {_one_line(booking.phone)}",
        f"  Email: {_one_line(booking.email)}",
    ]
    if booking.notes:
        lines.append("  Special request: yes — see the booking in your dashboard.")
    lines += ["", f"You can view or change this booking in {dashboard}.", ""]
    return subject, "\n".join(lines)


def _send_with_retry(*, to_email, subject, text, log_label, idempotency_key, started_at) -> bool:
    """One recipient. True once the provider accepted it; False after a
    non-retryable failure or when attempts/budget run out. Never raises."""
    for attempt in range(1, MAX_SEND_ATTEMPTS + 1):
        try:
            email_client.send_email(to_email=to_email, subject=subject, text=text,
                                    log_label=log_label, idempotency_key=idempotency_key)
            return True
        except RETRYABLE_ERRORS as error:
            code = getattr(error, "code", "error")
            if attempt == MAX_SEND_ATTEMPTS:
                logger.warning("Staff booking notification gave up after %s attempts (%s code=%s)",
                               attempt, log_label, code)
                return False
            wait = RETRY_BACKOFF_SECONDS[min(attempt - 1, len(RETRY_BACKOFF_SECONDS) - 1)]
            if _monotonic() - started_at + wait > RETRY_BUDGET_SECONDS:
                logger.warning("Staff booking notification retry budget used up (%s code=%s)", log_label, code)
                return False
            logger.info("Staff booking notification attempt %s failed, retrying (%s code=%s)",
                        attempt, log_label, code)
            _sleep(wait)
        except Exception as error:
            logger.warning("Staff booking notification failed, not retried (%s code=%s)",
                           log_label, getattr(error, "code", type(error).__name__))
            return False
    return False


def send_staff_booking_notification_task(booking_id: int, channel: str) -> None:
    """Never raises. Skips (with an id-only log line) when the booking is
    gone or not confirmed, staff were already notified, email isn't
    configured, or the restaurant has no verified booking staff."""
    db = SessionLocal()
    try:
        booking = db.get(models.Booking, booking_id)
        if booking is None or booking.status != "confirmed":
            logger.info("Staff booking notification skipped: booking missing or not confirmed (booking_id=%s)", booking_id)
            return
        if already_notified(db, booking):
            logger.info("Staff booking notification skipped: already sent (booking_id=%s)", booking_id)
            return
        if not email_client.is_email_configured():
            logger.info("Staff booking notification skipped: email not configured (booking_id=%s)", booking_id)
            return
        recipients = booking_staff_recipients(db, booking.restaurant_id)
        if not recipients:
            logger.info("Staff booking notification skipped: no verified booking staff (booking_id=%s restaurant_id=%s)",
                        booking_id, booking.restaurant_id)
            return
        restaurant = db.get(models.Restaurant, booking.restaurant_id)
        subject, text = build_email(restaurant.name if restaurant else "your restaurant", booking, channel)

        delivered = 0
        started_at = _monotonic()
        for recipient in recipients:
            if _send_with_retry(
                to_email=recipient, subject=subject, text=text,
                log_label=f"staff_booking booking_id={booking.id}",
                idempotency_key=notification_idempotency_key(booking, recipient),
                started_at=started_at,
            ):
                delivered += 1

        if delivered:
            record_audit_event(db, NOTIFIED_ACTION, actor_type=ACTOR_SYSTEM,
                               restaurant_id=booking.restaurant_id, details={"booking_id": booking.id})
            db.commit()
        logger.info("Staff booking notification finished (booking_id=%s recipients=%s delivered=%s)",
                    booking.id, len(recipients), delivered)
    except Exception:
        db.rollback()
        logger.exception("Unexpected error in staff booking notification (booking_id=%s)", booking_id)
    finally:
        db.close()
