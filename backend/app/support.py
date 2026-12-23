"""
Customer support cases (Receptionist Task 13).

A support case is created when the AI receptionist hands a conversation to
staff (request_staff_handoff, app/staff_handoff.py — now on the website
widget, /chat AND WhatsApp). One unresolved case per conversation: further
customer messages in that conversation are added to it, never a new case.

Staff work cases in the Support inbox (routers/support.py, admin "Support"
tab): assign, change priority and status, reply to the customer, and add
internal notes the customer can never see.

Status: new -> open -> in_progress -> waiting_for_customer -> resolved ->
closed, with reopen (resolved -> open). Every staff change names the case
`version` it was based on and is applied with an atomic
"UPDATE ... WHERE version = <seen>"; a stale view gets a conflict.

Truthful delivery of staff replies (and the resolution update):
  - WhatsApp: a free-form message is only allowed within 24 hours of the
    customer's last WhatsApp message (Meta's customer service window); no
    approved templates exist here, so outside it nothing is sent and the
    reply is marked "not sent — outside the WhatsApp 24-hour window".
  - Website / chat: by email only if the customer gave one (bounded retry,
    per-message Idempotency-Key); otherwise "not sent — no customer
    contact". Customers can also ask the AI (check_support_case), which
    shows staff replies only — never internal notes.
  - A message is claimed atomically (pending -> sending) before sending,
    so it is delivered at most once, and only "sent" is ever reported as sent.
"""

import json
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

from pydantic import EmailStr, TypeAdapter, ValidationError
from sqlalchemy import update
from sqlalchemy.orm import Session

from . import email_client, models, whatsapp_client
from . import staff_booking_notifications as sbn
from .audit import ACTOR_ANONYMOUS, record_audit_event
from .database import SessionLocal

logger = logging.getLogger(__name__)

CHECK_TOOL = "check_support_case"

NEW, OPEN, IN_PROGRESS, WAITING, RESOLVED, CLOSED = (
    "new", "open", "in_progress", "waiting_for_customer", "resolved", "closed")
STATUSES = (NEW, OPEN, IN_PROGRESS, WAITING, RESOLVED, CLOSED)
OPEN_STATUSES = (NEW, OPEN, IN_PROGRESS, WAITING)
STATUS_LABELS = {NEW: "New", OPEN: "Open", IN_PROGRESS: "In progress", WAITING: "Waiting for customer",
                 RESOLVED: "Resolved", CLOSED: "Closed"}
TRANSITIONS = {
    NEW: (OPEN, IN_PROGRESS, WAITING, RESOLVED, CLOSED),
    OPEN: (IN_PROGRESS, WAITING, RESOLVED, CLOSED),
    IN_PROGRESS: (OPEN, WAITING, RESOLVED, CLOSED),
    WAITING: (OPEN, IN_PROGRESS, RESOLVED, CLOSED),
    RESOLVED: (OPEN, CLOSED),          # reopen, or close for good
    CLOSED: (),
}
PRIORITIES = ("low", "normal", "high", "urgent")

KIND_CUSTOMER, KIND_REPLY, KIND_NOTE, KIND_UPDATE = "customer", "staff_reply", "internal_note", "customer_update"
CUSTOMER_VISIBLE = (KIND_REPLY, KIND_UPDATE)

PENDING, SENDING, SENT, FAILED = "pending", "sending", "sent", "failed"
NOT_SENT_WINDOW = "not_sent_whatsapp_window"
NOT_SENT_NO_CONTACT = "not_sent_no_contact"
NOT_SENT_EMAIL_OFF = "not_sent_email_unavailable"

WHATSAPP_WINDOW = timedelta(hours=24)
WHATSAPP_ATTEMPTS = 2
BODY_MAX = 4000
MAX_FAILED_LOOKUPS_PER_CONVERSATION = 5
_EMAIL = TypeAdapter(EmailStr)


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def reference(case: models.SupportCase) -> str:
    return f"SC-{case.id}"


def parse_reference(value) -> Optional[int]:
    match = re.fullmatch(r"\s*#?\s*(?:SC-?)?\s*(\d{1,9})\s*", str(value or ""), flags=re.IGNORECASE)
    return int(match.group(1)) if match else None


def _one_line(value, limit) -> str:
    return " ".join(str(value or "").split())[:limit]


def _digits(value) -> str:
    digits = re.sub(r"\D", "", str(value or ""))
    if digits.startswith("00"):
        return digits[2:]
    if digits.startswith("0"):
        return "44" + digits[1:]
    return digits


def default_priority(category: str) -> str:
    return {"allergy_or_safety": "urgent", "complaint": "high"}.get(category, "normal")


def open_case_for(db: Session, conversation_id: int) -> Optional[models.SupportCase]:
    return (db.query(models.SupportCase)
            .filter(models.SupportCase.conversation_id == conversation_id,
                    models.SupportCase.status.in_(OPEN_STATUSES)).first())


def _event(case, event_type, from_value, to_value, actor_type, actor_admin_user_id=None):
    return models.SupportCaseEvent(case_id=case.id, event_type=event_type, from_value=from_value,
                                   to_value=to_value, actor_type=actor_type, actor_admin_user_id=actor_admin_user_id)


# --- Creation (from the AI handoff) --------------------------------------------------

def clean_contact(args: dict, conversation: models.Conversation) -> dict:
    """Optional contact details the customer gave; a WhatsApp conversation
    already knows the customer's (verified) number."""
    email = _one_line(args.get("email"), 320) or None
    if email:
        try:
            email = _EMAIL.validate_python(email)
        except ValidationError:
            email = None
    phone = _one_line(args.get("phone"), 40) or None
    if conversation.channel == "whatsapp" and conversation.external_id:
        phone = conversation.external_id
    return {"customer_name": _one_line(args.get("customer_name"), 200) or None,
            "customer_phone": phone, "customer_email": email}


def create_or_reuse_case(db: Session, restaurant: models.Restaurant, conversation: models.Conversation, *,
                         category: str, subject: str, customer_message: Optional[str],
                         contact: dict) -> tuple:
    """(case, created). Not committed: the routers' persist_turn() commits it
    with the turn, so a case only exists if the customer got the reply."""
    existing = open_case_for(db, conversation.id)
    if existing is not None:
        for field, value in contact.items():          # fill in details the customer just gave
            if value and not getattr(existing, field):
                setattr(existing, field, value)
        return existing, False
    case = models.SupportCase(
        restaurant_id=restaurant.id, conversation_id=conversation.id, channel=conversation.channel,
        subject=_one_line(subject, 500), category=category, priority=default_priority(category), status=NEW,
        initial_message=(customer_message or "")[:BODY_MAX] or None, **contact,
    )
    db.add(case)
    db.flush()
    db.add(_event(case, "status", None, NEW, "customer"))
    if customer_message:
        db.add(models.SupportCaseMessage(case_id=case.id, kind=KIND_CUSTOMER, body=customer_message[:BODY_MAX]))
    db.flush()
    logger.info("Support case created (case_id=%s restaurant_id=%s channel=%s)",
                case.id, restaurant.id, conversation.channel)
    return case, True


def record_customer_message(db: Session, conversation: models.Conversation, text: str,
                            skip_case_ids=()) -> Optional[int]:
    """Called after a customer's turn is saved: adds the message to the
    conversation's open case (if any, and not created in this very turn);
    a case waiting for the customer goes back to Open. Commits."""
    case = open_case_for(db, conversation.id)
    if case is None or case.id in set(skip_case_ids) or not (text or "").strip():
        return None
    db.add(models.SupportCaseMessage(case_id=case.id, kind=KIND_CUSTOMER, body=text[:BODY_MAX]))
    if case.status == WAITING:
        db.add(_event(case, "status", WAITING, OPEN, "customer"))
        case.status = OPEN
        case.version = (case.version or 1) + 1
    case.updated_at = _now()
    db.commit()
    return case.id


# --- Staff changes ---------------------------------------------------------------------

class CaseConflict(Exception):
    """The case changed since the staff member loaded it, or the change isn't allowed."""

    def __init__(self, message: str, case: Optional[models.SupportCase] = None):
        super().__init__(message)
        self.case = case


def _apply(db: Session, case: models.SupportCase, expected_version: int, values: dict) -> None:
    values = {**values, "version": expected_version + 1, "updated_at": _now()}
    result = db.execute(
        update(models.SupportCase)
        .where(models.SupportCase.id == case.id, models.SupportCase.version == expected_version)
        .values(**values).execution_options(synchronize_session=False)
    )
    if result.rowcount != 1:
        db.rollback()
        db.expire_all()
        raise CaseConflict("This case was changed by someone else. It has been reloaded — please check and try again.",
                           db.get(models.SupportCase, case.id))


def change_status(db: Session, case: models.SupportCase, to_status: str, expected_version: int, actor) -> list:
    """Returns the ids of customer-facing messages to deliver (resolution update)."""
    if to_status not in TRANSITIONS.get(case.status, ()):
        raise CaseConflict(f"A case can't go from {STATUS_LABELS[case.status]} to "
                           f"{STATUS_LABELS.get(to_status, to_status)}.", case)
    from_status, now = case.status, _now()
    values = {"status": to_status}
    if to_status == RESOLVED:
        values["resolved_at"] = now
    if to_status == CLOSED:
        values["closed_at"] = now
    if from_status == RESOLVED and to_status == OPEN:
        values["resolved_at"] = None
    _apply(db, case, expected_version, values)
    db.add(_event(case, "status", from_status, to_status, actor.auth_method or "admin", actor.admin_user_id))
    deliver = []
    if to_status in (RESOLVED, CLOSED) and case.conversation_id:
        conversation = db.get(models.Conversation, case.conversation_id)
        if conversation is not None and conversation.needs_attention:
            conversation.needs_attention = False                 # keep "Needs attention" in step
            conversation.handoff_resolved_at = now
    if to_status == RESOLVED:
        restaurant = db.get(models.Restaurant, case.restaurant_id)
        update_msg = models.SupportCaseMessage(
            case_id=case.id, kind=KIND_UPDATE, delivery_status=PENDING, author_admin_user_id=actor.admin_user_id,
            body=(f"Your request {reference(case)} has been marked as resolved by "
                  f"{restaurant.name if restaurant else 'the restaurant'}. If you still need help, please get in touch."))
        db.add(update_msg)
        db.flush()
        deliver.append(update_msg.id)
    db.commit()
    return deliver


def assign(db: Session, case: models.SupportCase, admin_user_id: Optional[int], expected_version: int, actor) -> None:
    previous = case.assigned_admin_user_id
    _apply(db, case, expected_version, {"assigned_admin_user_id": admin_user_id})
    db.add(_event(case, "assignment", str(previous) if previous else None,
                  str(admin_user_id) if admin_user_id else None, actor.auth_method or "admin", actor.admin_user_id))
    db.commit()


def set_priority(db: Session, case: models.SupportCase, priority: str, expected_version: int, actor) -> None:
    previous = case.priority
    _apply(db, case, expected_version, {"priority": priority})
    db.add(_event(case, "priority", previous, priority, actor.auth_method or "admin", actor.admin_user_id))
    db.commit()


def add_staff_message(db: Session, case: models.SupportCase, kind: str, body: str, actor) -> models.SupportCaseMessage:
    message = models.SupportCaseMessage(
        case_id=case.id, kind=kind, body=body[:BODY_MAX], author_admin_user_id=actor.admin_user_id,
        delivery_status=PENDING if kind == KIND_REPLY else None)
    db.add(message)
    case.updated_at = _now()
    db.commit()
    db.refresh(message)
    return message


# --- Delivery to the customer ----------------------------------------------------------

def whatsapp_window_open(db: Session, conversation_id: int, now: Optional[datetime] = None) -> bool:
    last = (db.query(models.Message.created_at)
            .filter(models.Message.conversation_id == conversation_id, models.Message.role == "user")
            .order_by(models.Message.created_at.desc()).first())
    return bool(last and last[0] and (now or _now()) - last[0] <= WHATSAPP_WINDOW)


def deliver_message_task(message_id: int) -> None:
    """Delivers one staff reply / customer update, at most once. Never raises."""
    db = SessionLocal()
    try:
        claimed = db.execute(
            update(models.SupportCaseMessage)
            .where(models.SupportCaseMessage.id == message_id,
                   models.SupportCaseMessage.delivery_status == PENDING)
            .values(delivery_status=SENDING).execution_options(synchronize_session=False))
        db.commit()
        if claimed.rowcount != 1:
            return
        message = db.get(models.SupportCaseMessage, message_id)
        case = message.case
        restaurant = db.get(models.Restaurant, case.restaurant_id)
        name = restaurant.name if restaurant else "the restaurant"
        text = f"{name} — about your request {reference(case)}:\n\n{message.body}"
        status, channel = FAILED, None

        if case.channel == "whatsapp":
            channel = "whatsapp"
            conversation = db.get(models.Conversation, case.conversation_id) if case.conversation_id else None
            number = db.query(models.WhatsAppNumber).filter_by(restaurant_id=case.restaurant_id).first()
            if conversation is None or not conversation.external_id or number is None:
                status = NOT_SENT_NO_CONTACT
            elif not whatsapp_window_open(db, conversation.id):
                status = NOT_SENT_WINDOW
            else:
                for attempt in range(1, WHATSAPP_ATTEMPTS + 1):
                    try:
                        whatsapp_client.send_text_message(number.phone_number_id, conversation.external_id, text)
                        status = SENT
                        break
                    except whatsapp_client.WhatsAppSendError:
                        logger.warning("Support reply WhatsApp send failed (message_id=%s attempt=%s)",
                                       message_id, attempt)
                        if attempt < WHATSAPP_ATTEMPTS:
                            sbn._sleep(2.0)
        elif case.customer_email:
            channel = "email"
            if not email_client.is_email_configured():
                status = NOT_SENT_EMAIL_OFF
            else:
                subject = f"Update on your request {reference(case)} at {name}"
                greeting = f"Hi {_one_line(case.customer_name, 200)}," if case.customer_name else "Hi,"
                ok = sbn._send_with_retry(
                    to_email=case.customer_email, subject=subject, text=f"{greeting}\n\n{text}\n",
                    log_label=f"support_reply message_id={message_id}",
                    idempotency_key=f"support-message-{message_id}", started_at=sbn._monotonic())
                status = SENT if ok else FAILED
        else:
            status = NOT_SENT_NO_CONTACT

        message.delivery_status, message.delivery_channel = status, channel
        message.delivered_at = _now() if status == SENT else None
        db.commit()
        logger.info("Support message delivery (message_id=%s case_id=%s status=%s)", message_id, case.id, status)
    except Exception:
        db.rollback()
        logger.exception("Unexpected error delivering a support message (message_id=%s)", message_id)
        try:
            db.execute(update(models.SupportCaseMessage)
                       .where(models.SupportCaseMessage.id == message_id,
                              models.SupportCaseMessage.delivery_status == SENDING)
                       .values(delivery_status=FAILED).execution_options(synchronize_session=False))
            db.commit()
        except Exception:
            db.rollback()
    finally:
        db.close()


# --- Customer lookup through the AI ------------------------------------------------------

def make_support_lookup_handler(db: Session, restaurant: models.Restaurant,
                                conversation: models.Conversation) -> Callable[[dict], dict]:
    """check_support_case: the customer's case in THIS conversation, or by
    reference plus the phone or email on the case. Returns status and the
    staff replies / updates only — never internal notes."""

    def failures() -> int:
        since = _now() - timedelta(hours=1)
        return (db.query(models.AuditEvent)
                .filter(models.AuditEvent.action == "support.lookup_failed",
                        models.AuditEvent.restaurant_id == restaurant.id,
                        models.AuditEvent.created_at >= since,
                        models.AuditEvent.details == json.dumps({"conversation_id": conversation.id}))
                .count())

    def handle(args: dict) -> dict:
        if failures() >= MAX_FAILED_LOOKUPS_PER_CONVERSATION:
            return {"status": "locked", "reason": "Too many unsuccessful lookups. Please contact the restaurant."}
        case = None
        ref = parse_reference(args.get("support_reference"))
        if ref is None:
            case = (db.query(models.SupportCase)
                    .filter_by(restaurant_id=restaurant.id, conversation_id=conversation.id)
                    .order_by(models.SupportCase.id.desc()).first())
        else:
            candidate = db.query(models.SupportCase).filter_by(id=ref, restaurant_id=restaurant.id).first()
            if candidate is not None:
                same_conversation = candidate.conversation_id == conversation.id
                contact = str(args.get("contact") or "").strip()
                email_ok = bool(contact and candidate.customer_email
                                and contact.lower() == candidate.customer_email.lower())
                phone_ok = bool(len(_digits(contact)) >= 7 and candidate.customer_phone
                                and _digits(contact) == _digits(candidate.customer_phone))
                if same_conversation or email_ok or phone_ok:
                    case = candidate
        if case is None:
            if ref is not None:
                record_audit_event(db, "support.lookup_failed", actor_type=ACTOR_ANONYMOUS,
                                   restaurant_id=restaurant.id, details={"conversation_id": conversation.id})
                db.commit()
            return {"status": "not_found",
                    "reason": "No support request matches. A reference (e.g. SC-12) and the phone or email "
                              "used for it are needed."}
        replies = [m for m in case.messages if m.kind in CUSTOMER_VISIBLE][-5:]
        return {"status": "found", "support_reference": reference(case),
                "case_status": STATUS_LABELS.get(case.status, case.status),
                "staff_replies": [{"at": m.created_at.strftime("%Y-%m-%d %H:%M UTC"), "text": m.body}
                                  for m in replies],
                "what_to_tell_the_customer": "Report the status and any staff replies exactly. If there are no "
                                             "replies yet, say the team has not replied yet; promise nothing."}

    return handle
