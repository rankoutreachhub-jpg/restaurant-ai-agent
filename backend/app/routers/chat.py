"""
Chat API endpoint.

This is what the frontend widget calls every time the customer sends
a message. It:
  1. Looks up the restaurant's real data (knowledge.py)
  2. Resolves (or creates) this conversation's persisted record
     (Stage 3 Step 5 — see app/conversations.py) and its history
  3. Sends it + the conversation to Gemini (llm.py), along with a
     booking tool handler (Stage 2c) that Gemini can call once it has
     conversationally gathered every required booking field
  4. Persists the exchange and returns the reply

The booking tool handler (Stage 3 Step 6B: extracted into
app/booking_tool.py so WhatsApp uses exactly the same implementation)
is the ONLY thing standing between "the model decided to call
create_booking" and an actual database write. It always routes through
app/booking.py's create_booking() — the same function admin booking
management uses — so there is exactly one place that ever decides a
booking succeeded or checks availability. It just adapts Gemini's raw
(untrusted) call arguments into that function via the existing
schemas.BookingCreate validation, and turns the outcome into a small
structured result for the model to relay; it never writes anything
itself and never claims success on its own authority.

Receptionist Task 2: this endpoint is UNAUTHENTICATED, so it serves only
the server-configured demo restaurant (config.DEMO_CHAT_RESTAURANT_ID;
unset = disabled). A request naming any other restaurant gets the same
generic 404, and the booking tool is offered only when that restaurant's
own booking switch (WidgetConfig.booking_enabled) is on.

Conversation persistence never touches this contract: restaurant_id is
resolved server-side (the configured demo restaurant), and the
LLM never sees or controls conversation identity — llm.py itself is
completely unmodified by Step 5 (no new parameters, no changed return
shape). The only new signal chat.py needs — whether the model actually
called the booking tool this turn — is captured via a small mutable
flag closed over by make_booking_tool_handler (app/booking_tool.py),
not by changing llm.py's interface.
"""

import logging

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Response
from sqlalchemy.orm import Session

from .. import booking_policy, config, conversations, models, schemas, knowledge, llm, turn_recovery
from ..booking_management import make_manage_tool_handler, send_booking_change_notifications
from ..booking_notifications import send_confirmation_email_task
from .. import orders as order_service
from ..staff_booking_notifications import send_staff_booking_notification_task
from ..staff_handoff import make_handoff_tool_handler, schedule_notifications
from .. import support
from ..booking_tool import make_booking_tool_handler
from ..database import get_db
from ..rate_limit import chat_rate_limiter
from ..subscription_enforcement import check_conversation_quota, check_subscription_status_allows_service

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/chat",
    tags=["chat"],
    dependencies=[Depends(chat_rate_limiter)],
)

# One answer for every refusal (demo disabled, another restaurant named, or
# the configured restaurant missing): nothing reveals which restaurant ids
# exist or which one is the demo.
_NOT_FOUND = HTTPException(status_code=404, detail="Not found")


def _demo_restaurant_or_404(db: Session, requested_id) -> models.Restaurant:
    """The public demo chat serves ONLY config.DEMO_CHAT_RESTAURANT_ID
    (Receptionist Task 2). It is unauthenticated, so letting the caller
    choose the restaurant let anyone use any restaurant's assistant: create
    its bookings, consume its monthly conversation quota and AI spend, and
    make it send branded confirmation emails to any address."""
    demo_id = config.DEMO_CHAT_RESTAURANT_ID
    if demo_id is None or (requested_id is not None and requested_id != demo_id):
        raise _NOT_FOUND
    restaurant = db.query(models.Restaurant).filter(models.Restaurant.id == demo_id).first()
    if restaurant is None:
        logger.warning("Demo chat is configured for a restaurant that does not exist")
        raise _NOT_FOUND
    return restaurant


def _booking_enabled(db: Session, restaurant: models.Restaurant) -> bool:
    """The restaurant's online-booking switch — the one policy shared by
    the widget, /chat and WhatsApp (app/booking_policy.py). No settings row
    means no AI bookings — fail closed."""
    return booking_policy.online_booking_enabled(db, restaurant.id)


@router.post("", response_model=schemas.ChatResponse)
def chat(
    request: schemas.ChatRequest,
    response: Response,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
):
    try:
        restaurant = _demo_restaurant_or_404(db, request.restaurant_id)

        # Jantar SaaS Phase 3: a blocked subscription (past_due/canceled)
        # stops new customer AI service here, before any conversation is
        # touched — see app/subscription_enforcement.py.
        check_subscription_status_allows_service(db, restaurant.id)

        # Monthly conversation quota (Product Decision #1) is only
        # enforced on a request that is actually about to start a NEW
        # conversation — checked here, strictly before
        # get_or_create_conversation could flush one, via the read-only
        # peek conversation_exists_for_token. See
        # check_conversation_quota's docstring for why the ordering
        # matters.
        if not conversations.conversation_exists_for_token(db, restaurant, request.conversation_token):
            check_conversation_quota(db, restaurant.id)

        # Resolving conversation identity happens entirely server-side,
        # from the configured demo restaurant and the (optional)
        # conversation_token — never anything the LLM sees or supplies.
        # An unknown or cross-restaurant token behaves identically to no
        # token at all: silently start a new conversation for THIS
        # restaurant, never an error, never a hint either way.
        conversation, is_new = conversations.get_or_create_conversation(
            db, restaurant, request.conversation_token
        )
        # Server-persisted history always wins on a real resume — a
        # client-supplied `history` is only trusted when there is no
        # persisted conversation to resume from (is_new), which is also
        # exactly today's pre-Step-5 behavior, byte for byte.
        history = conversations.load_history(db, conversation) if not is_new else (request.history or [])

        restaurant_context = knowledge.build_restaurant_context(db, restaurant.id)

        tool_call_flag: list = []
        confirmed_booking_ids: list = []
        handoff_notify_ids: list = []
        support_case_ids: list = []        # Task 13: cases created/used this turn
        change_event_ids: list = []
        created_order_ids: list = []
        booking_on = _booking_enabled(db, restaurant)
        try:
            reply = llm.generate_reply(
                user_message=request.message,
                history=history,
                restaurant_context=restaurant_context,
                # No booking tool at all when the restaurant has bookings
                # switched off: the model cannot create one even if it tries.
                book_tool_handler=(
                    make_booking_tool_handler(db, restaurant, tool_call_flag, confirmed_booking_ids)
                    if booking_on
                    else None
                ),
                # Receptionist Task 11: change/cancel an existing booking, under
                # the same online-booking switch.
                manage_tool_handler=(
                    make_manage_tool_handler(db, restaurant, conversation, "web", tool_call_flag, change_event_ids)
                    if booking_on
                    else None
                ),
                # Receptionist Task 12: collection orders, only if the
                # restaurant switched online ordering on (opt-in).
                order_tool_handler=(
                    order_service.make_order_tool_handler(db, restaurant, conversation, "web", tool_call_flag,
                                                          created_order_ids)
                    if order_service.ordering_enabled(db, restaurant.id)
                    else None
                ),
                # Receptionist Task 4: staff handoff. The handoff state rides on
                # persist_turn()'s commit below, so it only exists if the
                # customer actually gets this reply.
                handoff_tool_handler=make_handoff_tool_handler(
                    db, restaurant, conversation, tool_call_flag, handoff_notify_ids,
                    customer_message=request.message, support_case_ids=support_case_ids,
                ),
                # Receptionist Task 13: customers check their support request.
                support_lookup_handler=support.make_support_lookup_handler(db, restaurant, conversation),
            )
        except Exception:
            # Receptionist Task 17: if this turn already SAVED a booking, change or
            # order before the AI failed, tell the customer exactly what was saved
            # and carry on (turn saved, notifications sent) instead of a false
            # "something went wrong". Nothing saved: the original error stands.
            reply = turn_recovery.recovery_reply(db, restaurant.id, confirmed_booking_ids,
                                                 change_event_ids, created_order_ids)
            if reply is None:
                raise
            logger.warning("AI reply failed after an action was saved; sent a recovery reply "
                           "(restaurant_id=%s channel=web)", restaurant.id)
            handoff_notify_ids.clear()      # an unsaved handoff was rolled back
            support_case_ids.clear()
            tool_call_flag.append(True)

        # Only reached once a reply genuinely exists — never on any
        # exception path below, including the case where the booking
        # tool already succeeded (and committed) but a later Gemini call
        # then fails: that turn is deliberately never persisted, so the
        # conversation never falsely shows a saved exchange for a reply
        # the customer never received. The booking itself is NOT rolled
        # back — see tests/test_chat_persistence.py for why that's
        # correct given the existing booking architecture.
        conversations.persist_turn(
            db, conversation,
            user_text=request.message,
            assistant_text=reply,
            triggered_tool_call=bool(tool_call_flag),
        )
        response.headers["X-Conversation-Token"] = conversation.public_token

        # Scheduled only here, on the success path — after the booking
        # (if any) has already committed AND the turn has already been
        # persisted — so a later email failure can never affect this
        # response or the booking itself. See app/booking_notifications.py.
        for booking_id in confirmed_booking_ids:
            background_tasks.add_task(send_confirmation_email_task, booking_id)
            # Receptionist Task 8: staff notification, a separate task after
            # the customer's own confirmation; both never raise.
            background_tasks.add_task(send_staff_booking_notification_task, booking_id, "web")
        schedule_notifications(background_tasks, db, handoff_notify_ids)
        # Task 13: a later message in a conversation with an open support case
        # is added to that case (never a new case).
        support.record_customer_message(db, conversation, request.message, skip_case_ids=support_case_ids)
        for change_event_id in dict.fromkeys(change_event_ids):
            background_tasks.add_task(send_booking_change_notifications, change_event_id)
        for order_id in dict.fromkeys(created_order_ids):
            event_id = order_service.received_event_id(db, order_id)
            if event_id:
                background_tasks.add_task(order_service.notify_customer_task, event_id)
            # Receptionist Task 17: staff are told about every new order.
            background_tasks.add_task(order_service.send_staff_order_notification_task, order_id)

        return schemas.ChatResponse(reply=reply)

    except HTTPException:
        raise
    except Exception:
        # Log the full error server-side (stack trace, Gemini error body,
        # etc.) but never expose that internal detail to the customer —
        # it could reveal implementation details or upstream error text.
        # Never logs message content or the conversation token.
        logger.exception("Unhandled error while generating a chat reply")
        raise HTTPException(
            status_code=500,
            detail="Sorry, something went wrong on our end. Please try again shortly.",
        )
