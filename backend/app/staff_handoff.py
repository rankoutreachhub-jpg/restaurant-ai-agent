"""
Human staff handoff for the AI receptionist (Receptionist Task 4).

Before this, the prompt told customers "I'll pass this to the team" but
nothing recorded or told anyone. Now the model can call the
request_staff_handoff tool (declared in app/llm.py), whose handler here:

  1. flags the conversation (needs_attention + reason + short summary) —
     on the request's own DB session, NOT committed here: the routers'
     persist_turn() commits it together with the turn, so a handoff only
     exists if the customer actually received the reply that mentions it;
  2. decides, truthfully, whether staff will be EMAILED:
       - only to verified staff recipients (see verified_staff_recipients);
       - at most once per open handoff (repeat requests in the same
         conversation send nothing until staff resolve it);
       - at most MAX_HANDOFF_EMAILS_PER_RESTAURANT_PER_HOUR per restaurant
         (bounded even if someone opens many conversations);
       - only when email sending is configured;
  3. returns a result telling the model exactly what it may say:
     staff_alerted == "email" (an email was scheduled) or "dashboard"
     (recorded for staff to review; the model must not claim anyone was
     notified).

The email itself is sent by send_handoff_notification_task, scheduled by
the router only after the turn is persisted. It contains no customer
messages or AI-written text — only restaurant, reason category,
conversation number and channel — so model output (which a customer can
influence) never reaches staff inboxes. Logs carry ids only.
"""

import hashlib
import logging
from datetime import datetime, timedelta, timezone
from typing import Callable, List, Optional

from sqlalchemy.orm import Session

from . import config, email_client, models
from .database import SessionLocal
from .roles import CONVERSATIONS_VIEW, RESTAURANT_ROLES, role_has_permission

logger = logging.getLogger(__name__)

HANDOFF_TOOL_NAME = "request_staff_handoff"

HANDOFF_REASONS = {
    "complaint": "Complaint",
    "allergy_or_safety": "Allergy, health or safety concern",
    "question_not_covered": "Question the assistant could not answer",
    "customer_requested_human": "Customer asked to speak to a person",
    "booking_issue": "Problem with a booking",          # Task 13
    "order_issue": "Problem with a food order",         # Task 13
    "other": "Other request needing staff",
}
SUMMARY_MAX_LENGTH = 500
MAX_RECIPIENTS = 5
MAX_HANDOFF_EMAILS_PER_RESTAURANT_PER_HOUR = 10

STATUS_SCHEDULED = "scheduled"
STATUS_SENT = "sent"
STATUS_FAILED = "failed"
STATUS_NO_RECIPIENT = "no_verified_recipient"
STATUS_NOT_CONFIGURED = "not_configured"
STATUS_RATE_LIMITED = "rate_limited"
_EMAIL_PROMISED = (STATUS_SCHEDULED, STATUS_SENT)

_SAY_EMAIL = (
    "A member of the restaurant team has been notified. Tell the customer that, "
    "without promising when they will reply or any outcome, and give them the "
    "support_reference so they can check on it."
)
_SAY_DASHBOARD = (
    "The request is recorded for the restaurant team to review, but nobody has been "
    "notified directly. Tell the customer it has been logged for the team; do NOT say "
    "anyone has been notified or will contact them, and offer the restaurant's phone "
    "number or email from RESTAURANT DATA if it is urgent. Give them the "
    "support_reference so they can check on it."
)


def _now() -> datetime:
    """Naive UTC, matching every other timestamp column."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _clean_summary(value) -> str:
    text = " ".join(str(value or "").split())   # one line, no control characters
    return text[:SUMMARY_MAX_LENGTH]


def _staff_roles(permission: str = CONVERSATIONS_VIEW) -> List[str]:
    return [r for r in RESTAURANT_ROLES if role_has_permission(r, permission)]


def verified_staff_recipients(db: Session, restaurant_id: int, permission: str = CONVERSATIONS_VIEW) -> List[str]:
    """Email addresses that may receive this restaurant's handoff alerts.

    Only an existing, active, password-activated restaurant user holding a
    role at THIS restaurant that can view conversations (owner, manager,
    front desk). Such an address was proven by a verification/activation
    link (signup) and cannot be changed through any API. Platform staff,
    API-key identities, deactivated or never-activated accounts, and the
    restaurant's public contact email are never used — no address is
    invented or guessed. `permission` selects which roles qualify
    (default: conversation access, for handoffs; booking notifications in
    app/staff_booking_notifications.py pass bookings.manage).
    """
    rows = (
        db.query(models.AdminUser.email)
        .join(models.AdminRestaurantAccess, models.AdminRestaurantAccess.admin_user_id == models.AdminUser.id)
        .filter(
            models.AdminRestaurantAccess.restaurant_id == restaurant_id,
            models.AdminRestaurantAccess.role.in_(_staff_roles(permission)),
            models.AdminUser.is_active.is_(True),
            models.AdminUser.email.isnot(None),
            models.AdminUser.password_hash.isnot(None),
            models.AdminUser.platform_role.is_(None),
        )
        .order_by(models.AdminUser.id)
        .distinct()
        .limit(MAX_RECIPIENTS)
        .all()
    )
    return [email for (email,) in rows if email]


def _recent_email_count(db: Session, restaurant_id: int) -> int:
    since = _now() - timedelta(hours=1)
    return (
        db.query(models.Conversation)
        .filter(
            models.Conversation.restaurant_id == restaurant_id,
            models.Conversation.handoff_email_at >= since,
            models.Conversation.handoff_email_status.in_(_EMAIL_PROMISED + (STATUS_FAILED,)),
        )
        .count()
    )


def _decide_email(db: Session, restaurant_id: int) -> str:
    if not email_client.is_email_configured():
        return STATUS_NOT_CONFIGURED
    if not verified_staff_recipients(db, restaurant_id):
        return STATUS_NO_RECIPIENT
    if _recent_email_count(db, restaurant_id) >= MAX_HANDOFF_EMAILS_PER_RESTAURANT_PER_HOUR:
        return STATUS_RATE_LIMITED
    return STATUS_SCHEDULED


def make_handoff_tool_handler(
    db: Session,
    restaurant: models.Restaurant,
    conversation: models.Conversation,
    tool_call_flag: list,
    notify_conversation_ids: list,
    *,
    customer_message: Optional[str] = None,
    support_case_ids: Optional[list] = None,
) -> Callable[[dict], dict]:
    """The request_staff_handoff handler for one request. Never raises for
    bad model input — returns {"status": "rejected", ...} instead, which
    the prompt forbids the model from presenting as a handoff.

    Receptionist Task 13: every handoff is also a support case (one open
    case per conversation, created or reused here and committed with the
    turn); the result carries its reference for the customer."""
    from . import support      # lazy: support imports modules that import this one

    def case_for(reason: str, summary: str, args: dict):
        case, created = support.create_or_reuse_case(
            db, restaurant, conversation, category=reason, subject=summary,
            customer_message=customer_message, contact=support.clean_contact(args, conversation))
        if created and support_case_ids is not None:
            # A NEW case already holds this turn's message as its first one;
            # a reused case gets it added after the turn is saved, like any
            # other follow-up (support.record_customer_message).
            support_case_ids.append(case.id)
        return support.reference(case)

    def handle(args: dict) -> dict:
        tool_call_flag.append(True)
        reason = str(args.get("reason") or "").strip()
        summary = _clean_summary(args.get("summary"))
        if reason not in HANDOFF_REASONS or not summary:
            return {"status": "rejected",
                    "reason": "A valid reason category and a short summary are required."}
        if conversation.restaurant_id != restaurant.id:   # defence in depth
            return {"status": "rejected", "reason": "Conversation not found."}

        if conversation.needs_attention:
            # Already open: no second email, however often it is asked.
            emailed = conversation.handoff_email_status in _EMAIL_PROMISED
            logger.info("Staff handoff already open (restaurant_id=%s conversation_id=%s)",
                        restaurant.id, conversation.id)
            return {"status": "already_flagged", "staff_alerted": "email" if emailed else "dashboard",
                    "support_reference": case_for(reason, summary, args),
                    "what_to_tell_the_customer": _SAY_EMAIL if emailed else _SAY_DASHBOARD}

        email_status = _decide_email(db, restaurant.id)
        now = _now()
        conversation.needs_attention = True
        conversation.handoff_count = (conversation.handoff_count or 0) + 1
        conversation.handoff_reason = reason
        conversation.handoff_summary = summary
        conversation.handoff_requested_at = now
        conversation.handoff_resolved_at = None
        conversation.handoff_email_status = email_status
        conversation.handoff_email_at = now if email_status == STATUS_SCHEDULED else None
        if email_status == STATUS_SCHEDULED:
            notify_conversation_ids.append(conversation.id)
        logger.info("Staff handoff requested (restaurant_id=%s conversation_id=%s email=%s)",
                    restaurant.id, conversation.id, email_status)
        emailed = email_status == STATUS_SCHEDULED
        return {"status": "handed_off", "staff_alerted": "email" if emailed else "dashboard",
                "support_reference": case_for(reason, summary, args),
                "what_to_tell_the_customer": _SAY_EMAIL if emailed else _SAY_DASHBOARD}

    return handle


def notification_idempotency_key(conversation: models.Conversation, recipient: str) -> str:
    created = conversation.created_at.isoformat() if conversation.created_at else ""
    raw = f"{conversation.id}|{conversation.restaurant_id}|{created}|{conversation.handoff_count}|{recipient.lower()}"
    return "staff-handoff-" + hashlib.sha256(raw.encode()).hexdigest()[:48]


def _email_text(restaurant_name: str, conversation: models.Conversation, case_ref: Optional[str] = None) -> tuple:
    reason = HANDOFF_REASONS.get(conversation.handoff_reason or "", HANDOFF_REASONS["other"])
    when = conversation.handoff_requested_at.strftime("%Y-%m-%d %H:%M UTC") if conversation.handoff_requested_at else ""
    dashboard = f"{config.FRONTEND_BASE_URL}/admin.html" if config.FRONTEND_BASE_URL else "your Jantar dashboard"
    subject = f"Customer needs attention at {restaurant_name}"
    text = (
        f"Hi,\n\n"
        f"The AI receptionist at {restaurant_name} has passed a customer conversation "
        f"to the team.\n\n"
        f"  Reason: {reason}\n"
        f"  Conversation: #{conversation.id} ({conversation.channel})\n"
        + (f"  Support case: {case_ref}\n" if case_ref else "") +
        f"  Flagged: {when}\n\n"
        f"Please sign in to {dashboard} to read the conversation and follow up, "
        f"then mark it resolved.\n\n"
        f"For privacy, customer messages are not included in this email.\n"
    )
    return subject, text


def send_handoff_notification_task(conversation_id: int, handoff_count: int) -> None:
    """Emails the restaurant's verified staff about one handoff. Runs after
    the response; never raises. Skips if the handoff was resolved or
    superseded meanwhile, or was already sent (idempotent)."""
    db = SessionLocal()
    try:
        conversation = db.get(models.Conversation, conversation_id)
        if (conversation is None or not conversation.needs_attention
                or conversation.handoff_count != handoff_count
                or conversation.handoff_email_status != STATUS_SCHEDULED):
            logger.info("Staff handoff email skipped (conversation_id=%s)", conversation_id)
            return
        recipients = verified_staff_recipients(db, conversation.restaurant_id)
        restaurant = db.get(models.Restaurant, conversation.restaurant_id)
        from . import support
        case = support.open_case_for(db, conversation.id)
        subject, text = _email_text(restaurant.name if restaurant else "your restaurant", conversation,
                                    support.reference(case) if case else None)
        delivered = 0
        for recipient in recipients:
            try:
                email_client.send_email(
                    to_email=recipient, subject=subject, text=text,
                    log_label=f"staff_handoff conversation_id={conversation.id}",
                    idempotency_key=notification_idempotency_key(conversation, recipient),
                )
                delivered += 1
            except Exception:
                logger.warning("Staff handoff email to one recipient failed (conversation_id=%s)",
                               conversation.id)
        conversation.handoff_email_status = STATUS_SENT if delivered else STATUS_FAILED
        db.commit()
        logger.info("Staff handoff email %s (conversation_id=%s recipients=%s delivered=%s)",
                    conversation.handoff_email_status, conversation.id, len(recipients), delivered)
    except Exception:
        db.rollback()
        logger.exception("Unexpected error in staff handoff email (conversation_id=%s)", conversation_id)
    finally:
        db.close()


def schedule_notifications(background_tasks, db: Session, notify_conversation_ids: Optional[list]) -> None:
    """Router helper: schedule each flagged conversation's email once,
    after persist_turn() has committed the handoff."""
    for conversation_id in dict.fromkeys(notify_conversation_ids or []):
        conversation = db.get(models.Conversation, conversation_id)
        if conversation is not None:
            background_tasks.add_task(send_handoff_notification_task, conversation_id, conversation.handoff_count)
