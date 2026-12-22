"""
Customer self-service booking changes and cancellations (Receptionist Task 11).

The AI receptionist can look up, change (date, time, party size) or cancel
an existing booking through three tools (declared in app/llm.py), offered
only on channels where the restaurant's online-booking switch is on
(app/booking_policy.py). Staff management in the dashboard is unchanged.

Ownership: every call must present the booking reference (#id from the
confirmation) AND the email address AND the phone number on that booking,
for THIS restaurant. Any mismatch gets one generic answer that never says
which detail was wrong or whether the reference exists. Guessing is
bounded: after MAX_FAILED_PER_CONVERSATION failures in a conversation
(per hour) or MAX_FAILED_PER_BOOKING for one reference (per day), online
management stops and the customer is asked to contact the restaurant.

Confirmation is enforced server-side, not left to the model:
  1. A call WITHOUT confirmation_code verifies ownership, validates the
     new details and availability, and stores a single-use proposal (an
     audit event) bound to this restaurant, conversation, booking, action
     and exact new values. It returns a short confirmation_code.
  2. A call WITH that code commits only if it comes in a LATER customer
     message than the proposal (so the customer has seen the read-back),
     within PROPOSAL_TTL, for the same booking and action, and only if the
     booking is still exactly as it was when proposed (otherwise the
     customer must re-confirm). Availability is re-checked by
     booking.update_booking(); on PostgreSQL the row is locked first.
  3. Re-sending the same code after success is a no-op ("already done").

History is never deleted: cancellation sets status "cancelled"; every
proposal, change, cancellation and failed verification is an audit event
(details hold ids and the before/after date, time and party size only).
After a successful change or cancellation the routers run
send_booking_change_notifications: staff (verified owner/manager/front
desk of this restaurant) and the customer (the email on the booking) are
told, once each, with the bounded retry from staff_booking_notifications.
"""

import hashlib
import json
import logging
import re
import secrets
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

from pydantic import ValidationError
from sqlalchemy.orm import Session

from . import email_client, models, schemas
from . import staff_booking_notifications as sbn
from .audit import ACTOR_ANONYMOUS, ACTOR_SYSTEM, record_audit_event
from .booking import BookingConflictError, check_availability, update_booking
from .database import SessionLocal

logger = logging.getLogger(__name__)

LOOKUP_TOOL = "lookup_booking"
CHANGE_TOOL = "change_booking"
CANCEL_TOOL = "cancel_booking"
MANAGE_TOOL_NAMES = (LOOKUP_TOOL, CHANGE_TOOL, CANCEL_TOOL)

PROPOSED = "booking.change_proposed"
CHANGED = "booking.customer_changed"
CANCELLED = "booking.customer_cancelled"
VERIFY_FAILED = "booking.verify_failed"
STAFF_NOTIFIED = "booking.change_staff_notified"
CUSTOMER_NOTIFIED = "booking.change_customer_notified"

PROPOSAL_TTL = timedelta(minutes=30)
MAX_FAILED_PER_CONVERSATION = 5          # per hour
MAX_FAILED_PER_BOOKING = 5               # per 24 hours

NOT_VERIFIED = {"status": "not_verified",
                "reason": "No booking matches those details. Check the booking reference, email and phone number."}
LOCKED = {"status": "locked",
          "reason": "Too many unsuccessful attempts. Please contact the restaurant directly to manage this booking."}


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _digits_phone(value) -> str:
    digits = re.sub(r"\D", "", str(value or ""))
    if digits.startswith("00"):
        digits = digits[2:]
    elif digits.startswith("0"):
        digits = "44" + digits[1:]            # UK national format -> international
    return digits


def _reference(value) -> Optional[int]:
    match = re.fullmatch(r"\s*#?\s*(\d{1,9})\s*", str(value or ""))
    return int(match.group(1)) if match else None


def _snapshot(booking: models.Booking) -> str:
    return f"{booking.status}|{booking.booking_date.isoformat()}|{booking.booking_time.isoformat(timespec='minutes')}|{booking.party_size}"


def _summary(booking: models.Booking) -> dict:
    return {"booking_reference": f"#{booking.id}", "booking_status": booking.status,
            "date": booking.booking_date.isoformat(), "weekday": booking.booking_date.strftime("%A"),
            "time": booking.booking_time.isoformat(timespec="minutes"), "party_size": booking.party_size}


def _details_like(**pairs) -> str:
    """An exact LIKE pattern for one key/value inside an audit details JSON
    string (written with sort_keys). The value is anchored to the character
    that must follow it (',' or '}'), so 5 never matches 50 or 51."""
    (key, value), = pairs.items()
    return f'%{json.dumps(key)}: {json.dumps(value)}' + "%"


def _exact(pattern: str):
    """Both anchored forms of a _details_like() pattern: value followed by
    ',' (more keys) or by '}' (last key)."""
    base = pattern[:-1]
    return models.AuditEvent.details.like(base + ",%") | models.AuditEvent.details.like(base + "}")


def _record(db: Session, action: str, restaurant_id: int, details: dict, actor_type: str = ACTOR_ANONYMOUS) -> int:
    """Writes and COMMITS the audit event on the request's own session at
    once (as create_booking() already does mid-turn), so a failed
    verification or a proposal counts even if the reply later fails. One
    session keeps this safe on SQLite's single writer as well as PostgreSQL."""
    record_audit_event(db, action, actor_type=actor_type, restaurant_id=restaurant_id, details=details)
    event = [o for o in db.new if isinstance(o, models.AuditEvent) and o.action == action][-1]
    db.commit()
    return event.id


def _failures(db: Session, restaurant_id: int, since: datetime, **pair) -> int:
    return (db.query(models.AuditEvent)
            .filter(models.AuditEvent.action == VERIFY_FAILED,
                    models.AuditEvent.restaurant_id == restaurant_id,
                    models.AuditEvent.created_at >= since,
                    _exact(_details_like(**pair)))
            .count())


def _customer_turns(db: Session, conversation: models.Conversation) -> int:
    return db.query(models.Message).filter_by(conversation_id=conversation.id, role="user").count()


def make_manage_tool_handler(
    db: Session,
    restaurant: models.Restaurant,
    conversation: models.Conversation,
    channel: str,
    tool_call_flag: list,
    change_event_ids: list,
) -> Callable[[str, dict], dict]:
    """One handler for lookup_booking / change_booking / cancel_booking on
    one request. Never raises for bad model input."""

    def verify(args: dict):
        """(booking, None) when the three details match a booking of THIS
        restaurant; otherwise (None, error_result)."""
        now = _now()
        reference = _reference(args.get("booking_reference"))
        if _failures(db, restaurant.id, now - timedelta(hours=1), conversation_id=conversation.id) \
                >= MAX_FAILED_PER_CONVERSATION:
            return None, LOCKED
        if reference is not None and _failures(db, restaurant.id, now - timedelta(days=1), booking_ref=reference) \
                >= MAX_FAILED_PER_BOOKING:
            return None, LOCKED
        booking = None
        if reference is not None:
            booking = db.query(models.Booking).filter_by(id=reference, restaurant_id=restaurant.id).first()
        email_ok = booking is not None and \
            str(args.get("email") or "").strip().lower() == (booking.email or "").strip().lower()
        phone = _digits_phone(args.get("phone"))
        phone_ok = booking is not None and len(phone) >= 7 and phone == _digits_phone(booking.phone)
        if booking is None or not (email_ok and phone_ok):
            _record(db, VERIFY_FAILED, restaurant.id,
                    {"booking_ref": reference if reference is not None else 0, "conversation_id": conversation.id})
            logger.info("Booking verification failed (restaurant_id=%s conversation_id=%s)",
                        restaurant.id, conversation.id)
            return None, NOT_VERIFIED
        return booking, None

    def lookup(args):
        booking, error = verify(args)
        return error or {"status": "found", **_summary(booking)}

    def proposal_for(code: str):
        return (db.query(models.AuditEvent)
                .filter(models.AuditEvent.action == PROPOSED,
                        models.AuditEvent.restaurant_id == restaurant.id,
                        _exact(_details_like(nonce=code)))
                .first())

    def committed_for(code: str):
        return (db.query(models.AuditEvent)
                .filter(models.AuditEvent.action.in_((CHANGED, CANCELLED)),
                        models.AuditEvent.restaurant_id == restaurant.id,
                        _exact(_details_like(nonce=code)))
                .first())

    def propose(action, booking, new_values, summary_text):
        code = secrets.token_hex(4).upper()
        _record(db, PROPOSED, restaurant.id, {
            "action": action, "booking_id": booking.id, "conversation_id": conversation.id, "nonce": code,
            "turns": _customer_turns(db, conversation), "snapshot": _snapshot(booking), **new_values,
        })
        return {"status": "needs_confirmation", "confirmation_code": code, "proposed_change": summary_text,
                "what_to_tell_the_customer": "Read this change back exactly and ask them to reply 'yes' to "
                                             "confirm. Nothing has changed yet."}

    def commit(action, booking, args):
        code = str(args.get("confirmation_code") or "").strip().upper()
        done = committed_for(code) if code else None
        if done is not None:
            details = json.loads(done.details)
            if details.get("booking_id") == booking.id:
                change_event_ids.append(done.id)          # re-notify safely (de-duplicated)
                return {"status": "already_done", **_summary(booking)}
        proposal = proposal_for(code) if code else None
        if proposal is None:
            return {"status": "rejected", "reason": "That confirmation code isn't valid. Ask again to start over."}
        p = json.loads(proposal.details)
        if p.get("action") != action or p.get("booking_id") != booking.id \
                or p.get("conversation_id") != conversation.id:
            return {"status": "rejected", "reason": "That confirmation code isn't valid. Ask again to start over."}
        if _now() - proposal.created_at > PROPOSAL_TTL:
            return {"status": "rejected", "reason": "That confirmation has expired. Ask again to start over."}
        if _customer_turns(db, conversation) <= p.get("turns", 0):
            return {"status": "rejected",
                    "reason": "The customer has not confirmed yet. Read the change back and wait for their reply."}

        locked = db.query(models.Booking).filter_by(id=booking.id, restaurant_id=restaurant.id) \
            .with_for_update().one()
        if _snapshot(locked) != p.get("snapshot"):
            return {"status": "rejected",
                    "reason": "This booking changed since it was confirmed. Check it again with the customer."}
        before = _summary(locked)
        try:
            if action == "cancel":
                update_booking(db, restaurant, locked, schemas.BookingUpdate(status="cancelled"))
            else:
                update_booking(db, restaurant, locked, schemas.BookingUpdate(**{
                    k: p[k] for k in ("booking_date", "booking_time", "party_size") if p.get(k) is not None}))
        except (BookingConflictError, ValidationError) as error:
            db.rollback()
            reason = str(error) if isinstance(error, BookingConflictError) else "Those details are no longer valid."
            return {"status": "rejected", "reason": reason}
        after = _summary(locked)
        event_id = _record(db, CANCELLED if action == "cancel" else CHANGED, restaurant.id, {
            "booking_id": locked.id, "nonce": code, "channel": channel,
            "from": f"{before['date']} {before['time']} x{before['party_size']}",
            "to": "cancelled" if action == "cancel" else f"{after['date']} {after['time']} x{after['party_size']}",
        }, actor_type=ACTOR_ANONYMOUS)
        change_event_ids.append(event_id)
        logger.info("Booking %s by customer (booking_id=%s restaurant_id=%s)",
                    "cancelled" if action == "cancel" else "changed", locked.id, restaurant.id)
        return {"status": "cancelled" if action == "cancel" else "changed", **after,
                "what_to_tell_the_customer": "Confirm exactly this. A confirmation email is being sent to the "
                                             "address on the booking."}

    def change(args):
        booking, error = verify(args)
        if error:
            return error
        if args.get("confirmation_code"):
            return commit("change", booking, args)
        if booking.status != "confirmed":
            return {"status": "rejected", "reason": "This booking is cancelled, so it can't be changed."}
        raw = {"booking_date": args.get("new_date") or None, "booking_time": args.get("new_time") or None,
               "party_size": args.get("new_party_size") or None}
        raw = {k: v for k, v in raw.items() if v is not None}
        if not raw:
            return {"status": "rejected", "reason": "Say what should change: date, time and/or party size."}
        try:
            update = schemas.BookingUpdate(**raw)
        except ValidationError:
            return {"status": "rejected", "reason": "Those new details aren't valid (date, time HH:MM or party size)."}
        new_date = update.booking_date or booking.booking_date
        new_time = update.booking_time or booking.booking_time
        new_size = update.party_size or booking.party_size
        if (new_date, new_time, new_size) == (booking.booking_date, booking.booking_time, booking.party_size):
            return {"status": "rejected", "reason": "That is already the booking's date, time and party size."}
        try:
            check_availability(db, restaurant, new_date, new_time, new_size, exclude_booking_id=booking.id)
        except BookingConflictError as conflict:
            return {"status": "rejected", "reason": str(conflict)}
        return propose("change", booking, {
            "booking_date": new_date.isoformat(), "booking_time": new_time.isoformat(timespec="minutes"),
            "party_size": new_size,
        }, f"Booking #{booking.id}: from {booking.booking_date} {booking.booking_time.isoformat(timespec='minutes')} "
           f"for {booking.party_size} to {new_date} {new_time.isoformat(timespec='minutes')} for {new_size}.")

    def cancel(args):
        booking, error = verify(args)
        if error:
            return error
        if args.get("confirmation_code"):
            return commit("cancel", booking, args)
        if booking.status != "confirmed":
            return {"status": "already_cancelled", **_summary(booking)}
        return propose("cancel", booking, {},
                       f"Cancel booking #{booking.id} on {booking.booking_date} at "
                       f"{booking.booking_time.isoformat(timespec='minutes')} for {booking.party_size}.")

    tools = {LOOKUP_TOOL: lookup, CHANGE_TOOL: change, CANCEL_TOOL: cancel}

    def handle(name: str, args: dict) -> dict:
        tool_call_flag.append(True)
        return tools[name](args or {})

    return handle


# --- Notifications -------------------------------------------------------------

def _notified(db: Session, action: str, change_event_id: int) -> bool:
    return db.query(models.AuditEvent.id).filter(
        models.AuditEvent.action == action,
        models.AuditEvent.details == json.dumps({"change_event_id": change_event_id}),
    ).first() is not None


def _key(kind: str, change_event_id: int, recipient: str) -> str:
    return f"booking-{kind}-{change_event_id}-" + hashlib.sha256(recipient.strip().lower().encode()).hexdigest()[:24]


def send_booking_change_notifications(change_event_id: int) -> None:
    """Staff + customer emails for one committed change or cancellation.
    Each audience at most once (durable audit marker); never raises."""
    db = SessionLocal()
    try:
        event = db.get(models.AuditEvent, change_event_id)
        if event is None or event.action not in (CHANGED, CANCELLED):
            return
        details = json.loads(event.details)
        booking = db.get(models.Booking, details["booking_id"])
        restaurant = db.get(models.Restaurant, event.restaurant_id)
        if booking is None or restaurant is None or booking.restaurant_id != restaurant.id:
            return
        if not email_client.is_email_configured():
            logger.info("Booking change notifications skipped: email not configured (booking_id=%s)", booking.id)
            return
        cancelled = event.action == CANCELLED
        when = f"{booking.booking_date.isoformat()} ({booking.booking_date.strftime('%A')}) at " \
               f"{booking.booking_time.isoformat(timespec='minutes')} for {booking.party_size}"
        label = f"booking_change booking_id={booking.id}"
        started = sbn._monotonic()
        name = sbn._one_line(booking.customer_name)

        if not _notified(db, STAFF_NOTIFIED, change_event_id):
            recipients = sbn.booking_staff_recipients(db, restaurant.id)
            what = "cancelled" if cancelled else "changed"
            subject = f"Booking #{booking.id} {what} by the customer at {restaurant.name}"
            source = sbn.CHANNEL_LABELS.get(details.get("channel"), "online")
            lines = [
                "Hi,", "",
                f"A customer has {what} their booking at {restaurant.name} through the {source}.", "",
                f"  Booking reference: #{booking.id}",
                f"  Customer: {name}",
                f"  Was: {details.get('from')}",
                f"  Now: {'cancelled' if cancelled else when}",
                f"  Phone: {sbn._one_line(booking.phone)}",
                f"  Email: {sbn._one_line(booking.email)}", "",
            ]
            text = "\n".join(lines)
            delivered = sum(1 for r in recipients if sbn._send_with_retry(
                to_email=r, subject=subject, text=text, log_label=f"staff_{label}",
                idempotency_key=_key("staff", change_event_id, r), started_at=started))
            if delivered:
                record_audit_event(db, STAFF_NOTIFIED, actor_type=ACTOR_SYSTEM, restaurant_id=restaurant.id,
                                   details={"change_event_id": change_event_id})
                db.commit()

        if not _notified(db, CUSTOMER_NOTIFIED, change_event_id):
            subject = (f"Booking cancelled at {restaurant.name}" if cancelled
                       else f"Booking changed at {restaurant.name}")
            body = (f"Your booking at {restaurant.name} (reference #{booking.id}) has been cancelled."
                    if cancelled else
                    f"Your booking at {restaurant.name} (reference #{booking.id}) has been changed. "
                    f"It is now on {when}.")
            text = (f"Hi {name},\n\n{body}\n\nIf you didn't ask for this, please contact "
                    f"{restaurant.name} straight away.\n")
            if sbn._send_with_retry(to_email=booking.email, subject=subject, text=text,
                                    log_label=f"customer_{label}",
                                    idempotency_key=_key("customer", change_event_id, booking.email),
                                    started_at=started):
                record_audit_event(db, CUSTOMER_NOTIFIED, actor_type=ACTOR_SYSTEM, restaurant_id=restaurant.id,
                                   details={"change_event_id": change_event_id})
                db.commit()
    except Exception:
        db.rollback()
        logger.exception("Unexpected error in booking change notifications (change_event_id=%s)", change_event_id)
    finally:
        db.close()

