"""
Public widget endpoints (Stage 4 — Production Customer Widget).

GET /widget/{widget_key}/config (Phase B) and POST /widget/{widget_key}/chat
(Phase C) are this project's only genuinely public, unauthenticated
endpoints beyond legacy /chat: no X-Admin-API-Key, no admin_rate_limiter.
Both only ever act on a restaurant's PUBLIC branding/config
(app/models.py:WidgetConfig) — never anything from the admin surface,
and never the internal restaurant_id.

Security shape, mirroring app/authz.py's existing "don't let a 403
confirm existence" reasoning: an unknown widget_key and a known-but-
paused one (is_active=False) return the exact same generic 404 on
BOTH routes below — both conditions are checked in a single query
predicate, so there is one code path, not two branches that could
drift apart and start leaking which case actually applied.

CORS is deliberately unchanged in Phase C: these routes sit under the
existing app-wide CORSMiddleware (ALLOWED_ORIGINS) like every other
route in this app, not yet under any per-widget allowed-origin logic —
a later phase's concern, not this one's.
"""

import logging

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Response
from sqlalchemy.orm import Session

from .. import booking_policy, conversations, knowledge, llm, models, schemas, turn_recovery
from ..booking_management import make_manage_tool_handler, send_booking_change_notifications
from ..booking_notifications import send_confirmation_email_task
from .. import orders as order_service
from ..staff_booking_notifications import send_staff_booking_notification_task
from ..booking_tool import make_booking_tool_handler
from ..staff_handoff import make_handoff_tool_handler, schedule_notifications
from .. import support
from ..database import get_db
from ..rate_limit import widget_chat_rate_limiter, widget_config_rate_limiter
from ..subscription_enforcement import check_conversation_quota, check_subscription_status_allows_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/widget", tags=["Widget (public)"])

_NOT_FOUND = HTTPException(status_code=404, detail="Widget not found")


def _get_active_widget_config_or_404(db: Session, widget_key: str) -> models.WidgetConfig:
    config = (
        db.query(models.WidgetConfig)
        .filter(
            models.WidgetConfig.widget_key == widget_key,
            models.WidgetConfig.is_active,
        )
        .first()
    )
    if not config:
        raise _NOT_FOUND
    return config


@router.get(
    "/{widget_key}/config",
    response_model=schemas.WidgetPublicConfigOut,
    dependencies=[Depends(widget_config_rate_limiter)],
)
def get_public_widget_config(widget_key: str, db: Session = Depends(get_db)):
    config = _get_active_widget_config_or_404(db, widget_key)
    restaurant = config.restaurant

    return schemas.WidgetPublicConfigOut(
        widget_key=config.widget_key,
        restaurant_name=restaurant.name,
        welcome_message=config.welcome_message or f"Hiya! Welcome to {restaurant.name}.",
        primary_language=config.primary_language,
        logo_url=config.logo_url,
        accent_color=config.accent_color,
        booking_enabled=config.booking_enabled,
    )


# =========================================================
# WIDGET CHAT (Stage 4 Phase C)
# =========================================================
# Deliberately mirrors routers/chat.py's shape as closely as possible —
# same conversation-persistence primitives, same shared booking tool
# handler, same "persist only after a reply genuinely exists" rule —
# with exactly one difference in identity resolution: tenant comes
# SOLELY from widget_key (never a client-supplied restaurant_id, which
# this endpoint's request schema doesn't even have a field for), and
# the conversation-resume token travels as a request header
# (X-Conversation-Token) instead of a request-body field, since
# widget_key already occupies the URL and there is no legacy
# body-field contract to preserve here the way there is for /chat.

@router.post(
    "/{widget_key}/chat",
    response_model=schemas.ChatResponse,
    dependencies=[Depends(widget_chat_rate_limiter)],
)
def widget_chat(
    widget_key: str,
    request: schemas.WidgetChatRequest,
    http_request: Request,
    response: Response,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
):
    try:
        config = _get_active_widget_config_or_404(db, widget_key)
        restaurant = config.restaurant

        # Jantar SaaS Phase 3: same enforcement as routers/chat.py — see
        # app/subscription_enforcement.py and that module's docstrings
        # for the full rationale.
        check_subscription_status_allows_service(db, restaurant.id)

        incoming_token = http_request.headers.get("X-Conversation-Token")
        # See routers/chat.py's identical check for why this must run
        # BEFORE get_or_create_conversation, not after.
        if not conversations.conversation_exists_for_token(db, restaurant, incoming_token):
            check_conversation_quota(db, restaurant.id)

        conversation, is_new = conversations.get_or_create_conversation(
            db, restaurant, incoming_token, channel="widget"
        )
        history = conversations.load_history(db, conversation) if not is_new else []

        restaurant_context = knowledge.build_restaurant_context(db, restaurant.id)

        tool_call_flag: list = []
        # Filled only by bookings the tool actually CONFIRMED (a rejected
        # attempt adds nothing) — Receptionist Task 3.
        confirmed_booking_ids: list = []
        handoff_notify_ids: list = []
        support_case_ids: list = []        # Task 13: cases created/used this turn
        change_event_ids: list = []
        created_order_ids: list = []
        # The restaurant's online-booking policy, shared with /chat and
        # WhatsApp (app/booking_policy.py) — the same setting as
        # config.booking_enabled, read in one place.
        booking_on = booking_policy.online_booking_enabled(db, restaurant.id)
        book_tool_handler = (
            make_booking_tool_handler(db, restaurant, tool_call_flag, confirmed_booking_ids)
            if booking_on
            else None
        )
        # Receptionist Task 11: change/cancel an existing booking, same switch.
        manage_tool_handler = (
            make_manage_tool_handler(db, restaurant, conversation, "widget", tool_call_flag, change_event_ids)
            if booking_on
            else None
        )

        try:
            reply = llm.generate_reply(
                user_message=request.message,
                history=history,
                restaurant_context=restaurant_context,
                book_tool_handler=book_tool_handler,
                manage_tool_handler=manage_tool_handler,
                # Receptionist Task 12: collection orders, opt-in per restaurant.
                order_tool_handler=(
                    order_service.make_order_tool_handler(db, restaurant, conversation, "widget", tool_call_flag,
                                                          created_order_ids)
                    if order_service.ordering_enabled(db, restaurant.id)
                    else None
                ),
                # Receptionist Task 4: staff handoff — committed with the turn
                # by persist_turn() below, like routers/chat.py.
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
                           "(restaurant_id=%s channel=widget)", restaurant.id)
            handoff_notify_ids.clear()      # an unsaved handoff was rolled back
            support_case_ids.clear()
            tool_call_flag.append(True)

        # Only reached once a reply genuinely exists — see
        # routers/chat.py's identical comment for why a turn that failed
        # (including the booking-succeeds-but-final-reply-fails case) is
        # deliberately never persisted, and why the booking itself is
        # NOT rolled back.
        conversations.persist_turn(
            db, conversation,
            user_text=request.message,
            assistant_text=reply,
            triggered_tool_call=bool(tool_call_flag),
        )
        response.headers["X-Conversation-Token"] = conversation.public_token

        # Receptionist Task 3: the same confirmation email /chat sends,
        # scheduled the same way — only here, on the success path, after
        # the booking committed AND the turn persisted — so an email
        # failure can never affect this response or the booking. Each id
        # is scheduled at most once per request; send_confirmation_email_task
        # is itself idempotent per booking (confirmation_sent_at + a stable
        # Resend Idempotency-Key).
        for booking_id in dict.fromkeys(confirmed_booking_ids):
            background_tasks.add_task(send_confirmation_email_task, booking_id)
            # Receptionist Task 8: staff notification, a separate task after
            # the customer's own confirmation; both never raise.
            background_tasks.add_task(send_staff_booking_notification_task, booking_id, "widget")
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
        # Same discipline as routers/chat.py: log the full error
        # server-side, never expose internal detail to the customer,
        # never log message content or the conversation token.
        logger.exception("Unhandled error while generating a widget chat reply")
        raise HTTPException(
            status_code=500,
            detail="Sorry, something went wrong on our end. Please try again shortly.",
        )
