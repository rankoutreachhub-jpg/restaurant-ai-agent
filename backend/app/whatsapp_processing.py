"""
Core WhatsApp message-processing pipeline (Stage 3 Step 6B).

Runs entirely inside a BackgroundTasks callback, AFTER
routers/whatsapp.py has already sent Meta its HTTP 200 ack — so nothing
here can delay that ack, and nothing here ever runs on the request's own
DB session (which may already be closed by the time this executes); it
opens and closes its own.

Pipeline, matching the approved Step 6B architecture exactly:
    phone_number_id -> restaurant resolution
    -> message deduplication
    -> WhatsApp conversation resolution (24-hour window; app/conversations.py)
    -> load persisted history
    -> Gemini reply generation (app/llm.py)
    -> shared booking tool handler (app/booking_tool.py — same as web chat)
    -> Meta Send API (app/whatsapp_client.py)
    -> persist the successful user + assistant turn

Every step that decides to stop processing a message (unknown
phone_number_id, duplicate message, invalid sender number, rate limit,
unsupported message type, Gemini failure, Send API failure) does so by
returning quietly and logging one operational-fact line — never by
raising an exception that would surface anywhere, since there is no
request left to surface it to.

The turn is committed to the database ONLY after send_text_message()
has itself succeeded (see the final block below). If Gemini fails, nothing
is sent and nothing is persisted. If the booking tool handler succeeds
(a real, committed booking — see app/booking_tool.py) but the LATER
Send API call then fails, the booking is real and is deliberately NOT
rolled back (there is no compensating-transaction mechanism, the same
tradeoff already accepted for web chat — see
tests/test_chat_persistence.py) — but the turn is never falsely
persisted, exactly mirroring web chat's own failure semantics.

v1 has no persistent retry queue (no Redis/Celery/RQ/other broker — see
routers/whatsapp.py). A message dropped at any step above is simply
lost; the operator finds out only via the logged operational fact, not
via any automatic retry.
"""

import logging
from typing import Optional

from fastapi import HTTPException

from . import booking_policy, conversations, knowledge, llm, models, turn_recovery, whatsapp_client
from .booking_tool import make_booking_tool_handler
from . import orders as order_service
from .booking_management import make_manage_tool_handler, send_booking_change_notifications
from .staff_booking_notifications import send_staff_booking_notification_task
from . import support
from .staff_handoff import make_handoff_tool_handler, send_handoff_notification_task
from .database import SessionLocal
from .phone import InvalidPhoneNumberError, normalize_whatsapp_phone
from .rate_limit import whatsapp_rate_limiter
from .subscription_enforcement import (
    check_conversation_quota,
    check_subscription_status_allows_service,
    check_whatsapp_allowed,
)

logger = logging.getLogger(__name__)


def _resolve_restaurant(db, phone_number_id: str) -> Optional[models.Restaurant]:
    """The ONLY way a webhook's phone_number_id becomes a restaurant —
    an unrecognised phone_number_id returns None, which the caller
    treats as "drop this message", never "guess a restaurant"."""
    mapping = (
        db.query(models.WhatsAppNumber)
        .filter(models.WhatsAppNumber.phone_number_id == phone_number_id)
        .first()
    )
    if not mapping:
        return None
    return (
        db.query(models.Restaurant)
        .filter(models.Restaurant.id == mapping.restaurant_id)
        .first()
    )


def _is_duplicate_message(db, external_message_id: str) -> bool:
    return (
        db.query(models.Message)
        .filter(models.Message.external_message_id == external_message_id)
        .first()
        is not None
    )


def _extract_text(message: dict) -> Optional[str]:
    """Only plain text messages are handled in v1 (rich media, buttons,
    location, interactive lists are explicitly out of scope — see the
    Step 6B plan). Anything else returns None so the caller drops it."""
    if message.get("type") != "text":
        return None
    body = (message.get("text") or {}).get("body")
    if not body or not body.strip():
        return None
    return body


def process_incoming_message(phone_number_id: str, message: dict) -> None:
    """
    Entry point scheduled by routers/whatsapp.py's BackgroundTasks for
    each message in an already-signature-verified webhook payload.
    Never raises — every failure path logs and returns.
    """
    # Bookings the shared booking tool confirms during this message (Task 9).
    confirmed_booking_ids: list = []
    # Committed customer changes/cancellations (Task 11), notified in finally.
    change_event_ids: list = []
    created_order_ids: list = []      # Task 12: confirmed in the AI's own reply
    db = SessionLocal()
    try:
        restaurant = _resolve_restaurant(db, phone_number_id)
        if restaurant is None:
            logger.warning(
                "WhatsApp message dropped: unknown phone_number_id (phone_number_id=%s)",
                phone_number_id,
            )
            return

        # Jantar SaaS Phase 3: a downgraded/blocked restaurant stops
        # receiving AI-generated WhatsApp replies even though its
        # WhatsAppNumber mapping row is left in place — see
        # app/subscription_enforcement.py. Both checks raise
        # HTTPException, caught here exactly like whatsapp_rate_limiter's
        # own check() below: log an operational fact and drop the
        # message, never raise further (there is no request to raise to).
        try:
            check_subscription_status_allows_service(db, restaurant.id)
            check_whatsapp_allowed(db, restaurant.id)
        except HTTPException:
            logger.warning(
                "WhatsApp message dropped: restaurant's subscription/plan does not allow "
                "AI service (restaurant_id=%s)",
                restaurant.id,
            )
            return

        external_message_id = message.get("id")
        if not external_message_id:
            logger.warning(
                "WhatsApp message dropped: missing message id (restaurant_id=%s)",
                restaurant.id,
            )
            return

        if _is_duplicate_message(db, external_message_id):
            logger.info(
                "WhatsApp duplicate message detected, skipping (restaurant_id=%s)",
                restaurant.id,
            )
            return

        raw_from = message.get("from")
        try:
            customer_phone = normalize_whatsapp_phone(raw_from)
        except InvalidPhoneNumberError:
            logger.warning(
                "WhatsApp message dropped: invalid sender phone number (restaurant_id=%s)",
                restaurant.id,
            )
            return

        rate_limit_key = f"{phone_number_id}:{customer_phone}"
        try:
            whatsapp_rate_limiter.check(rate_limit_key)
        except HTTPException:
            logger.warning(
                "WhatsApp message dropped: rate limit exceeded (restaurant_id=%s)",
                restaurant.id,
            )
            return

        text_body = _extract_text(message)
        if text_body is None:
            logger.info(
                "WhatsApp message dropped: unsupported message type (restaurant_id=%s)",
                restaurant.id,
            )
            return

        # Same monthly conversation-quota rule as web/widget chat
        # (Product Decision #1), checked BEFORE
        # get_or_create_whatsapp_conversation for the same reason as
        # routers/chat.py — see check_conversation_quota's docstring.
        # The underlying counter (current_period_conversation_count)
        # already counts across every channel together, so a restaurant
        # capped on web/widget traffic cannot bypass its plan's monthly
        # limit by moving to WhatsApp.
        if not conversations.whatsapp_conversation_exists(db, restaurant, customer_phone):
            try:
                check_conversation_quota(db, restaurant.id)
            except HTTPException:
                logger.warning(
                    "WhatsApp message dropped: monthly AI conversation quota reached "
                    "(restaurant_id=%s)",
                    restaurant.id,
                )
                return

        conversation, is_new = conversations.get_or_create_whatsapp_conversation(
            db, restaurant, customer_phone
        )
        history = conversations.load_history(db, conversation) if not is_new else []

        restaurant_context = knowledge.build_restaurant_context(db, restaurant.id)

        tool_call_flag: list = []
        handoff_notify_ids: list = []      # Task 13: WhatsApp now hands off to staff too
        support_case_ids: list = []
        booking_on = booking_policy.online_booking_enabled(db, restaurant.id)
        try:
            reply = llm.generate_reply(
                user_message=text_body,
                history=history,
                restaurant_context=restaurant_context,
                # Receptionist Task 10: the restaurant's online-booking switch
                # now applies to WhatsApp too (app/booking_policy.py). Off:
                # no booking tool, and the AI says plainly it can't book here.
                book_tool_handler=(
                    make_booking_tool_handler(db, restaurant, tool_call_flag, confirmed_booking_ids)
                    if booking_on
                    else None
                ),
                # Receptionist Task 11: change/cancel an existing booking.
                manage_tool_handler=(
                    make_manage_tool_handler(db, restaurant, conversation, "whatsapp", tool_call_flag,
                                             change_event_ids)
                    if booking_on
                    else None
                ),
                # Receptionist Task 13: staff handoff + support cases on WhatsApp
                # (before this, the prompt promised a follow-up nobody received).
                handoff_tool_handler=make_handoff_tool_handler(
                    db, restaurant, conversation, tool_call_flag, handoff_notify_ids,
                    customer_message=text_body, support_case_ids=support_case_ids,
                ),
                support_lookup_handler=support.make_support_lookup_handler(db, restaurant, conversation),
                # Receptionist Task 12: collection orders, opt-in per restaurant.
                # Later status updates reach the customer on WhatsApp.
                order_tool_handler=(
                    order_service.make_order_tool_handler(db, restaurant, conversation, "whatsapp",
                                                          tool_call_flag, created_order_ids)
                    if order_service.ordering_enabled(db, restaurant.id)
                    else None
                ),
            )
        except Exception:
            # A booking tool call may already have committed inside
            # generate_reply() before a later failure — see this
            # module's docstring for why that is not rolled back.
            logger.exception(
                "WhatsApp: Gemini reply generation failed (restaurant_id=%s)",
                restaurant.id,
            )
            # Receptionist Task 17: tell the customer exactly what this turn
            # saved (booking / change / order) and carry on as a normal turn;
            # if nothing was saved, a short "please try again" instead of
            # silence, and the turn is not persisted (unchanged).
            reply = turn_recovery.recovery_reply(db, restaurant.id, confirmed_booking_ids,
                                                 change_event_ids, created_order_ids)
            if reply is None:
                try:
                    whatsapp_client.send_text_message(phone_number_id, customer_phone,
                                                      turn_recovery.try_again_message(restaurant))
                except whatsapp_client.WhatsAppSendError:
                    logger.warning("WhatsApp: 'try again' message failed too (restaurant_id=%s)", restaurant.id)
                return
            handoff_notify_ids.clear()      # an unsaved handoff was rolled back
            support_case_ids.clear()
            tool_call_flag.append(True)

        try:
            whatsapp_client.send_text_message(phone_number_id, customer_phone, reply)
        except whatsapp_client.WhatsAppSendError:
            logger.warning(
                "WhatsApp: outbound send failed, turn not persisted (restaurant_id=%s)",
                restaurant.id,
            )
            return

        conversations.persist_turn(
            db, conversation,
            user_text=text_body,
            assistant_text=reply,
            triggered_tool_call=bool(tool_call_flag),
            external_message_id=external_message_id,
        )
        # Task 13: only once the turn (and with it the handoff/case) is saved.
        for conversation_id in dict.fromkeys(handoff_notify_ids):
            send_handoff_notification_task(conversation_id, conversation.handoff_count)
        support.record_customer_message(db, conversation, text_body, skip_case_ids=support_case_ids)
        logger.info("WhatsApp message processed successfully (restaurant_id=%s)", restaurant.id)
    finally:
        db.close()
        # Receptionist Task 9: tell the restaurant's staff about every booking
        # this message actually SAVED — even when the reply or the WhatsApp
        # send failed afterwards, because the booking still stands (see the
        # module docstring). Runs after the session is closed; the task opens
        # its own session, de-duplicates per booking and never raises. No
        # customer email is sent on WhatsApp (unchanged).
        for booking_id in dict.fromkeys(confirmed_booking_ids):
            send_staff_booking_notification_task(booking_id, "whatsapp")
        # Task 11: a committed change/cancellation is notified even if the reply
        # failed afterwards (it still stands); de-duplicated, never raises.
        for change_event_id in dict.fromkeys(change_event_ids):
            send_booking_change_notifications(change_event_id)
        # Receptionist Task 17: staff are told about every new order this
        # message saved (even if the reply failed); de-duplicated, never raises.
        for order_id in dict.fromkeys(created_order_ids):
            order_service.send_staff_order_notification_task(order_id)
