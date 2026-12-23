"""
Kitchen order management (Receptionist Task 12).

Customers place COLLECTION orders through the AI receptionist (website
widget, /chat, WhatsApp) when the restaurant has switched online ordering
on (WidgetConfig.ordering_enabled — opt-in, off by default). Staff work the
orders on the kitchen board (routers/orders.py, frontend admin "Orders" tab).

Truthfulness:
  - Items must be on THIS restaurant's menu; names and prices are copied
    at order time. The total is an ESTIMATE and nothing is paid online —
    no payment processing exists for orders, so an order is never "paid".
  - The customer is told an order was RECEIVED. Only staff move it on;
    the AI reports any later status only from check_order_status, and
    customer updates (accepted / ready / cancelled) are sent only after a
    member of staff has actually set that status.

Statuses: new -> accepted -> preparing -> ready -> completed, and
cancelled from any non-final status. Each change is an append-only
OrderStatusEvent (who, when). A change is applied with an atomic
"UPDATE ... WHERE status = <expected>", so two people pressing buttons at
once cannot both succeed (the second gets a conflict and the board reloads).

Duplicates: each order has a dedupe_key (conversation + phone + exact
items); the unique (restaurant_id, dedupe_key) constraint means a repeated
request returns the existing order, even when two arrive at once.
"""

import hashlib
import json
import logging
import re
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from typing import Callable, Optional

from pydantic import EmailStr, TypeAdapter, ValidationError
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from . import config, email_client, inventory, models, whatsapp_client
from . import staff_booking_notifications as sbn
from .database import SessionLocal
from .roles import ORDERS_MANAGE

logger = logging.getLogger(__name__)

PLACE_ORDER_TOOL = "place_order"
ORDER_STATUS_TOOL = "check_order_status"
ORDER_TOOL_NAMES = (PLACE_ORDER_TOOL, ORDER_STATUS_TOOL)

NEW, ACCEPTED, PREPARING, READY, COMPLETED, CANCELLED = (
    "new", "accepted", "preparing", "ready", "completed", "cancelled")
STATUSES = (NEW, ACCEPTED, PREPARING, READY, COMPLETED, CANCELLED)
STATUS_LABELS = {NEW: "New", ACCEPTED: "Accepted", PREPARING: "Preparing", READY: "Ready",
                 COMPLETED: "Completed", CANCELLED: "Cancelled"}
TRANSITIONS = {
    NEW: (ACCEPTED, CANCELLED),
    ACCEPTED: (PREPARING, CANCELLED),
    PREPARING: (READY, CANCELLED),
    READY: (COMPLETED, CANCELLED),
    COMPLETED: (),
    CANCELLED: (),
}
CUSTOMER_UPDATE_STATUSES = (ACCEPTED, READY, CANCELLED)

MAX_LINES, MAX_QUANTITY, MAX_TOTAL_ITEMS = 30, 20, 100
CHANNEL_LABELS = {"web": "website chat", "widget": "website widget", "whatsapp": "WhatsApp"}
_EMAIL = TypeAdapter(EmailStr)


def ordering_enabled(db: Session, restaurant_id: int) -> bool:
    """The restaurant's opt-in online-ordering switch. No settings row: off."""
    row = (db.query(models.WidgetConfig.ordering_enabled)
           .filter(models.WidgetConfig.restaurant_id == restaurant_id).first())
    return bool(row and row[0])


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _one_line(value, limit) -> str:
    return " ".join(str(value or "").split())[:limit]


def _phone_digits(value) -> str:
    digits = re.sub(r"\D", "", str(value or ""))
    if digits.startswith("00"):
        return digits[2:]
    if digits.startswith("0"):
        return "44" + digits[1:]
    return digits


def _norm(name) -> str:
    return " ".join(str(name or "").lower().split())


def _money(value: float) -> str:
    return f"£{value:.2f}"


def order_summary(order: models.Order) -> dict:
    return {
        "order_reference": f"#{order.id}",
        "order_status": STATUS_LABELS.get(order.status, order.status),
        "items": [{"item": i.name, "quantity": i.quantity, **({"instructions": i.instructions}
                                                               if i.instructions else {})} for i in order.items],
        "estimated_total": _money(order.estimated_total),
        "payment": "Not paid online — the customer pays the restaurant when collecting.",
    }


def make_order_tool_handler(
    db: Session,
    restaurant: models.Restaurant,
    conversation: models.Conversation,
    channel: str,
    tool_call_flag: list,
    created_order_ids: list,
) -> Callable[[str, dict], dict]:
    """place_order / check_order_status for one request. Never raises for
    bad model input; returns {"status": "rejected", "reason": ...}."""

    def reject(reason):
        return {"status": "rejected", "reason": reason}

    def place(args: dict) -> dict:
        name = _one_line(args.get("customer_name"), 200)
        phone = _one_line(args.get("phone"), 40)
        if not name:
            return reject("The customer's name is needed.")
        if len(_phone_digits(phone)) < 7:
            return reject("A valid phone number is needed.")
        email = _one_line(args.get("email"), 320) or None
        if email:
            try:
                email = _EMAIL.validate_python(email)
            except ValidationError:
                return reject("That email address isn't valid. It's optional — leave it out if unsure.")
        lines = args.get("items")
        if not isinstance(lines, Sequence) or isinstance(lines, (str, bytes)) or not lines:
            return reject("The order has no items.")
        if len(lines) > MAX_LINES:
            return reject(f"Please keep an order to at most {MAX_LINES} different items.")

        menu = db.query(models.MenuItem).filter(models.MenuItem.restaurant_id == restaurant.id).all()
        by_name = {}
        for item in menu:
            by_name.setdefault(_norm(item.name), []).append(item)
        resolved, unknown, ambiguous = [], [], []
        for line in lines:
            if not isinstance(line, Mapping):
                return reject("Each item needs a name and a quantity.")
            matches = by_name.get(_norm(line.get("item")), [])
            category = _norm(line.get("category"))
            if category and len(matches) > 1:
                matches = [m for m in matches if _norm(m.category) == category]
            try:
                quantity = int(line.get("quantity"))
            except (TypeError, ValueError):
                return reject("Each item needs a whole-number quantity.")
            if not 1 <= quantity <= MAX_QUANTITY:
                return reject(f"Quantities must be between 1 and {MAX_QUANTITY}.")
            if not matches:
                unknown.append(_one_line(line.get("item"), 60) or "(blank)")
            elif len(matches) > 1:
                ambiguous.append(matches[0].name)
            else:
                resolved.append((matches[0], quantity, _one_line(line.get("instructions"), 200) or None))
        if unknown:
            return reject("Not on the menu: " + ", ".join(unknown) + ". Only items on the menu can be ordered.")
        # Receptionist Task 14: sold-out items (and items whose ingredients are
        # recorded as out of stock) can't be ordered; never offer them.
        state = inventory.menu_availability(db, restaurant.id)
        unavailable = [m.name for m, _, _ in resolved if state.get(m.id) and state[m.id].status != inventory.AVAILABLE]
        if unavailable:
            return reject("Not available to order right now: " + ", ".join(unavailable)
                          + ". Don't offer these items; nothing has been ordered.")
        if ambiguous:
            return reject("More than one menu item is called " + ", ".join(ambiguous) + "; say which category.")
        if sum(q for _, q, _ in resolved) > MAX_TOTAL_ITEMS:
            return reject(f"Please keep an order to at most {MAX_TOTAL_ITEMS} items in total.")

        content = sorted((m.id, q, i or "") for m, q, i in resolved)
        dedupe_key = hashlib.sha256(
            json.dumps([conversation.id, _phone_digits(phone), content]).encode()).hexdigest()

        existing = db.query(models.Order).filter_by(restaurant_id=restaurant.id, dedupe_key=dedupe_key).first()
        if existing is not None:
            tool_call_flag.append(True)
            return {"status": "duplicate", **order_summary(existing),
                    "what_to_tell_the_customer": "This order was already received; don't place it again."}

        order = models.Order(
            restaurant_id=restaurant.id, conversation_id=conversation.id, channel=channel, status=NEW,
            customer_name=name, phone=phone, email=email, notes=_one_line(args.get("notes"), 300) or None,
            estimated_total=round(sum(m.price * q for m, q, _ in resolved), 2), dedupe_key=dedupe_key,
        )
        for menu_item, quantity, instructions in resolved:
            order.items.append(models.OrderItem(menu_item_id=menu_item.id, name=menu_item.name,
                                                unit_price=menu_item.price, quantity=quantity,
                                                instructions=instructions))
        order.events.append(models.OrderStatusEvent(from_status=None, to_status=NEW, actor_type="customer"))
        db.add(order)
        try:
            db.commit()
        except IntegrityError:                       # a simultaneous identical request won the race
            db.rollback()
            existing = db.query(models.Order).filter_by(restaurant_id=restaurant.id, dedupe_key=dedupe_key).one()
            tool_call_flag.append(True)
            return {"status": "duplicate", **order_summary(existing),
                    "what_to_tell_the_customer": "This order was already received; don't place it again."}
        db.refresh(order)
        tool_call_flag.append(True)
        created_order_ids.append(order.id)
        logger.info("Order received (order_id=%s restaurant_id=%s channel=%s)", order.id, restaurant.id, channel)
        return {"status": "received", **order_summary(order),
                "what_to_tell_the_customer": "Give the order reference and say the order has been received and "
                                             "the kitchen will confirm it. It is NOT accepted or ready yet. "
                                             "Payment is taken by the restaurant on collection."}

    def status(args: dict) -> dict:
        match = re.fullmatch(r"\s*#?\s*(\d{1,9})\s*", str(args.get("order_reference") or ""))
        order = None
        if match:
            order = db.query(models.Order).filter_by(id=int(match.group(1)), restaurant_id=restaurant.id).first()
        digits = _phone_digits(args.get("phone"))
        if order is None or len(digits) < 7 or digits != _phone_digits(order.phone):
            return {"status": "not_found",
                    "reason": "No order matches that reference and phone number."}
        return {"status": "found", **order_summary(order)}

    tools = {PLACE_ORDER_TOOL: place, ORDER_STATUS_TOOL: status}

    def handle(name: str, args: dict) -> dict:
        tool_call_flag.append(True)
        return tools[name](args or {})

    return handle


# --- Staff status changes ---------------------------------------------------------

class TransitionError(Exception):
    """The requested change is not allowed (status_code 409 for the API)."""

    def __init__(self, message: str, current_status: Optional[str] = None):
        super().__init__(message)
        self.current_status = current_status


def change_status(db: Session, restaurant_id: int, order_id: int, to_status: str, expected_status: str,
                  *, actor_type: str, actor_admin_user_id: Optional[int]) -> models.OrderStatusEvent:
    """Atomically moves an order from expected_status to to_status, or
    raises TransitionError. Caller has already checked permissions; the
    order must belong to restaurant_id (else LookupError)."""
    order = db.query(models.Order).filter_by(id=order_id, restaurant_id=restaurant_id).first()
    if order is None:
        raise LookupError("order not found")
    if to_status not in STATUSES or expected_status not in STATUSES:
        raise TransitionError("Unknown status.", order.status)
    if to_status not in TRANSITIONS[expected_status]:
        raise TransitionError(
            f"An order can't go from {STATUS_LABELS[expected_status]} to {STATUS_LABELS[to_status]}.", order.status)
    result = db.execute(
        update(models.Order)
        .where(models.Order.id == order_id, models.Order.restaurant_id == restaurant_id,
               models.Order.status == expected_status)
        .values(status=to_status, updated_at=_now())
        .execution_options(synchronize_session=False)
    )
    if result.rowcount != 1:
        db.rollback()
        db.expire_all()
        current = db.query(models.Order.status).filter_by(id=order_id).scalar()
        raise TransitionError(
            f"This order is now {STATUS_LABELS.get(current, current)} — someone else updated it.", current)
    event = models.OrderStatusEvent(order_id=order_id, from_status=expected_status, to_status=to_status,
                                    actor_type=actor_type, actor_admin_user_id=actor_admin_user_id)
    db.add(event)
    # Receptionist Task 14: ingredient deduction on acceptance (exactly once)
    # and restoration on cancel-before-cooking, in this same transaction.
    stock_alerts = inventory.on_order_status_change(db, order_id, expected_status, to_status,
                                                    actor_type, actor_admin_user_id)
    db.commit()
    db.refresh(event)
    event.stock_alerts = stock_alerts
    logger.info("Order status changed (order_id=%s restaurant_id=%s %s->%s)",
                order_id, restaurant_id, expected_status, to_status)
    return event


# --- Customer communication --------------------------------------------------------

def _customer_text(restaurant_name: str, order: models.Order, status: str) -> Optional[str]:
    ref = f"#{order.id}"
    if status == NEW:
        items = "\n".join(f"  {i.quantity} x {i.name}" + (f" ({i.instructions})" if i.instructions else "")
                          for i in order.items)
        return (f"Your order {ref} at {restaurant_name} has been received:\n\n{items}\n\n"
                f"Estimated total: {_money(order.estimated_total)} — not paid online; please pay the "
                f"restaurant when you collect. The kitchen will confirm your order shortly.")
    if status == ACCEPTED:
        return f"Your order {ref} at {restaurant_name} has been accepted by the kitchen."
    if status == READY:
        return f"Your order {ref} at {restaurant_name} is ready for collection."
    if status == CANCELLED:
        return (f"Your order {ref} at {restaurant_name} has been cancelled by the restaurant. "
                f"Please contact them if you have any questions.")
    return None


def notify_customer_task(event_id: int) -> None:
    """Tells the customer about ONE status event, at most once
    (customer_notified_at). WhatsApp orders: a WhatsApp message (the AI's
    own reply already confirmed receipt, so "new" is skipped there). Other
    orders: an email, only if the customer gave one. Never raises."""
    db = SessionLocal()
    try:
        event = db.get(models.OrderStatusEvent, event_id)
        if event is None or event.customer_notified_at is not None:
            return
        order = event.order
        if event.to_status != NEW and event.to_status not in CUSTOMER_UPDATE_STATUSES:
            return
        restaurant = db.get(models.Restaurant, order.restaurant_id)
        text = _customer_text(restaurant.name if restaurant else "the restaurant", order, event.to_status)
        sent = False
        if order.channel == "whatsapp":
            if event.to_status == NEW:
                return
            conversation = db.get(models.Conversation, order.conversation_id) if order.conversation_id else None
            number = db.query(models.WhatsAppNumber).filter_by(restaurant_id=order.restaurant_id).first()
            if conversation is None or not conversation.external_id or number is None:
                logger.info("Order update not sent: no WhatsApp route (order_id=%s)", order.id)
                return
            # Receptionist Task 17: same rule as support replies (Task 13) --
            # free-text WhatsApp messages only within Meta's 24-hour window
            # since the customer's last message; no approved templates exist.
            from .support import whatsapp_window_open
            if not whatsapp_window_open(db, conversation.id):
                logger.info("Order update not sent: outside WhatsApp's 24-hour window (order_id=%s)", order.id)
                return
            try:
                whatsapp_client.send_text_message(number.phone_number_id, conversation.external_id, text)
                sent = True
            except whatsapp_client.WhatsAppSendError:
                logger.warning("Order update WhatsApp send failed (order_id=%s status=%s)", order.id, event.to_status)
        elif order.email and email_client.is_email_configured():
            subject = f"Order #{order.id} at {restaurant.name if restaurant else 'the restaurant'}: " \
                      f"{STATUS_LABELS[event.to_status].lower() if event.to_status != NEW else 'received'}"
            sent = sbn._send_with_retry(
                to_email=order.email, subject=subject, text=f"Hi {_one_line(order.customer_name, 200)},\n\n{text}\n",
                log_label=f"order_update order_id={order.id}", idempotency_key=f"order-event-{event.id}",
                started_at=sbn._monotonic())
        if sent:
            event.customer_notified_at = _now()
            db.commit()
            logger.info("Order update sent to customer (order_id=%s status=%s)", order.id, event.to_status)
    except Exception:
        db.rollback()
        logger.exception("Unexpected error sending an order update (event_id=%s)", event_id)
    finally:
        db.close()


# --- Staff notification of a new order (Receptionist Task 17) -------------------------

STAFF_NOTIFIED_ACTION = "order.staff_notified"


def build_staff_email(restaurant_name: str, order: models.Order) -> tuple:
    """No phone number or email address: staff see those on the Orders board."""
    lines = [f"New collection order #{order.id} at {restaurant_name} "
             f"({CHANNEL_LABELS.get(order.channel, order.channel)}).", ""]
    for item in order.items:
        lines.append(f"  {item.quantity} x {item.name}" + (f" ({item.instructions})" if item.instructions else ""))
    if order.notes:
        lines += ["", "  The customer added a note — see the order on the board."]
    lines += ["", f"Estimated total {_money(order.estimated_total)} — not paid online; the customer pays on collection.",
              "", "It is NOT accepted yet. Accept or cancel it on the Orders board:",
              f"{config.FRONTEND_BASE_URL.rstrip('/')}/admin.html", ""]
    return f"New order #{order.id} — {restaurant_name}", "\n".join(lines)


def send_staff_order_notification_task(order_id: int) -> None:
    """Emails this restaurant's verified order staff (owner, manager, front
    desk, kitchen staff, waiter) about one new order, at most once (durable
    audit marker; per-recipient idempotency key; bounded retry). Never raises;
    skipped when email isn't configured or no verified staff exist."""
    db = SessionLocal()
    try:
        order = db.get(models.Order, order_id)
        if order is None:
            return
        marker = json.dumps({"order_id": order.id}, sort_keys=True)
        if db.query(models.AuditEvent.id).filter(models.AuditEvent.action == STAFF_NOTIFIED_ACTION,
                                                 models.AuditEvent.restaurant_id == order.restaurant_id,
                                                 models.AuditEvent.details == marker).first():
            return
        if not email_client.is_email_configured():
            logger.info("Staff order notification skipped: email not configured (order_id=%s)", order.id)
            return
        from .staff_handoff import verified_staff_recipients
        recipients = list(dict.fromkeys(verified_staff_recipients(db, order.restaurant_id, permission=ORDERS_MANAGE)))
        if not recipients:
            logger.info("Staff order notification skipped: no verified order staff (order_id=%s)", order.id)
            return
        restaurant = db.get(models.Restaurant, order.restaurant_id)
        subject, text = build_staff_email(restaurant.name if restaurant else "your restaurant", order)
        started, delivered = sbn._monotonic(), 0
        for recipient in recipients:
            key = "staff-order-" + hashlib.sha256(f"{order.id}|{recipient.lower()}".encode()).hexdigest()[:48]
            if sbn._send_with_retry(to_email=recipient, subject=subject, text=text,
                                    log_label=f"staff_order order_id={order.id}", idempotency_key=key,
                                    started_at=started):
                delivered += 1
        if delivered:
            from .audit import record_audit_event
            record_audit_event(db, STAFF_NOTIFIED_ACTION, actor_type="system", restaurant_id=order.restaurant_id,
                               details={"order_id": order.id})
            db.commit()
        logger.info("Staff order notification finished (order_id=%s recipients=%s delivered=%s)",
                    order.id, len(recipients), delivered)
    except Exception:
        db.rollback()
        logger.exception("Unexpected error in staff order notification (order_id=%s)", order_id)
    finally:
        db.close()


def received_event_id(db: Session, order_id: int) -> Optional[int]:
    return (db.query(models.OrderStatusEvent.id)
            .filter_by(order_id=order_id, to_status=NEW).order_by(models.OrderStatusEvent.id).scalar())
