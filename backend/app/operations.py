"""
Restaurant operations overview (Receptionist Task 15).

Read-only figures for the manager dashboard and the AI manager assistant,
computed directly from the existing modules' own tables. Nothing here
writes anything, and no figure is estimated or invented:

  bookings   models.Booking            (date-only rows; "confirmed"/"cancelled")
  orders     models.Order + OrderStatusEvent (Task 12)
  support    models.SupportCase + SupportCaseEvent (Task 13)
  inventory  models.InventoryItem + StockMovement, menu availability (Task 14)
  handoffs   models.Conversation.needs_attention (Task 4)
  activity   the rows above plus the audit log for booking changes

Not available (and therefore never reported): revenue, profit, payments
(no online payment exists — an order's "estimated_total" is a menu-price
estimate, not money received, so it is left out), staff rotas, footfall.

"Today" is the restaurant's UK calendar day (Europe/London,
app/restaurant_time.py); timestamps are stored as naive UTC, so a UK day
is converted to its exact UTC bounds (23, 24 or 25 hours long across the
clock changes).

Attention rules (documented thresholds, used by the dashboard and the AI):
  - an order waiting for acceptance longer than ORDER_ACCEPT_WAIT_MINUTES;
  - an order ready but not collected for longer than READY_WAIT_MINUTES;
  - an open urgent/high support case that is unassigned, or unchanged for
    longer than SUPPORT_STALE_HOURS;
  - an unresolved staff handoff;
  - an inventory item that is out of stock, or low;
  - a day in the next BOOKING_LOOKAHEAD_DAYS whose booked covers reach
    BOOKING_PRESSURE_PERCENT of seating capacity (a whole-day total, not
    people seated at once — stated as such).
"""

from datetime import date, datetime, time, timedelta, timezone
from typing import Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

from . import inventory, models, orders, restaurant_time, support

ORDER_ACCEPT_WAIT_MINUTES = 10
READY_WAIT_MINUTES = 30
SUPPORT_STALE_HOURS = 4
BOOKING_LOOKAHEAD_DAYS = 7
BOOKING_PRESSURE_PERCENT = 80
ACTIVITY_LIMIT = 50
MAX_PAST_DAYS = 366
MAX_FUTURE_DAYS = 60

NOT_AVAILABLE = ("Revenue, profit and payments: not recorded — Jantar AI takes no online payment, "
                 "so no money figures exist.")


def _now_utc() -> datetime:
    return restaurant_time._utc_now().astimezone(timezone.utc).replace(tzinfo=None)


def uk_day_bounds(day: date) -> tuple:
    """[start, end) of a UK calendar day as naive UTC datetimes."""
    tz = restaurant_time.RESTAURANT_TIMEZONE
    start = datetime.combine(day, time.min, tzinfo=tz).astimezone(timezone.utc).replace(tzinfo=None)
    end = datetime.combine(day + timedelta(days=1), time.min, tzinfo=tz).astimezone(timezone.utc).replace(tzinfo=None)
    return start, end


def _iso(value: Optional[datetime]) -> Optional[str]:
    return value.isoformat() if value else None


def _minutes_since(value: datetime, now: datetime) -> int:
    return max(0, int((now - value).total_seconds() // 60))


def check_day(day: Optional[date]) -> date:
    today = restaurant_time.today()
    day = day or today
    if day < today - timedelta(days=MAX_PAST_DAYS) or day > today + timedelta(days=MAX_FUTURE_DAYS):
        raise ValueError(f"Choose a date within the last {MAX_PAST_DAYS} days or the next {MAX_FUTURE_DAYS}.")
    return day


# --- Bookings -------------------------------------------------------------------------

def bookings_for_day(db: Session, restaurant: models.Restaurant, day: date) -> dict:
    rows = db.query(models.Booking).filter(models.Booking.restaurant_id == restaurant.id,
                                           models.Booking.booking_date == day).all()
    confirmed = [b for b in rows if b.status == "confirmed"]
    return {"date": day.isoformat(), "confirmed": len(confirmed),
            "cancelled": sum(1 for b in rows if b.status == "cancelled"),
            "covers": sum(b.party_size for b in confirmed), "seating_capacity": restaurant.seating_capacity}


def booking_outlook(db: Session, restaurant: models.Restaurant, start: date, days: int) -> list:
    end = start + timedelta(days=days)
    rows = (db.query(models.Booking.booking_date, func.count(models.Booking.id), func.sum(models.Booking.party_size))
            .filter(models.Booking.restaurant_id == restaurant.id, models.Booking.status == "confirmed",
                    models.Booking.booking_date >= start, models.Booking.booking_date < end)
            .group_by(models.Booking.booking_date).all())
    by_day = {d: (int(n), int(c or 0)) for d, n, c in rows}
    out = []
    for offset in range(days):
        day = start + timedelta(days=offset)
        n, covers = by_day.get(day, (0, 0))
        capacity = restaurant.seating_capacity or 0
        out.append({"date": day.isoformat(), "weekday": day.strftime("%A"), "bookings": n, "covers": covers,
                    "percent_of_daily_capacity": round(100 * covers / capacity) if capacity else None})
    return out


# --- Orders ---------------------------------------------------------------------------

def _last_change(db: Session, order_ids) -> dict:
    if not order_ids:
        return {}
    return dict(db.query(models.OrderStatusEvent.order_id, func.max(models.OrderStatusEvent.created_at))
                .filter(models.OrderStatusEvent.order_id.in_(order_ids))
                .group_by(models.OrderStatusEvent.order_id).all())


def orders_for_day(db: Session, restaurant_id: int, day: date) -> dict:
    start, end = uk_day_bounds(day)
    rows = (db.query(models.Order.status, func.count(models.Order.id))
            .filter(models.Order.restaurant_id == restaurant_id, models.Order.created_at >= start,
                    models.Order.created_at < end)
            .group_by(models.Order.status).all())
    by_status = {s: 0 for s in orders.STATUSES}
    by_status.update({s: int(n) for s, n in rows})
    return {"date": day.isoformat(), "placed": sum(by_status.values()), "by_status": by_status}


def live_orders(db: Session, restaurant_id: int) -> dict:
    """Orders as they stand NOW (not date-filtered)."""
    now = _now_utc()
    active = (db.query(models.Order)
              .filter(models.Order.restaurant_id == restaurant_id,
                      models.Order.status.in_((orders.NEW, orders.ACCEPTED, orders.PREPARING, orders.READY)))
              .order_by(models.Order.created_at, models.Order.id).all())
    changed = _last_change(db, [o.id for o in active])

    def row(o):
        since = changed.get(o.id) or o.created_at
        return {"order_reference": f"#{o.id}", "order_id": o.id, "status": o.status,
                "minutes_in_status": _minutes_since(since, now), "items": sum(i.quantity for i in o.items)}

    rows = [row(o) for o in active]
    return {"awaiting_acceptance": [r for r in rows if r["status"] == orders.NEW],
            "in_kitchen": [r for r in rows if r["status"] in (orders.ACCEPTED, orders.PREPARING)],
            "ready_for_collection": [r for r in rows if r["status"] == orders.READY]}


# --- Support -------------------------------------------------------------------------------

def support_summary(db: Session, restaurant_id: int, day: Optional[date] = None) -> dict:
    now = _now_utc()
    open_cases = (db.query(models.SupportCase)
                  .filter(models.SupportCase.restaurant_id == restaurant_id,
                          models.SupportCase.status.in_(support.OPEN_STATUSES))
                  .order_by(models.SupportCase.created_at).all())
    by_status = {s: 0 for s in support.OPEN_STATUSES}
    for c in open_cases:
        by_status[c.status] += 1
    priority = [c for c in open_cases if c.priority in ("urgent", "high")]
    result = {"open": len(open_cases), "by_status": by_status,
              "urgent": sum(1 for c in open_cases if c.priority == "urgent"),
              "high": sum(1 for c in open_cases if c.priority == "high"),
              "unassigned": sum(1 for c in open_cases if c.assigned_admin_user_id is None),
              "urgent_and_high": [{"reference": support.reference(c), "case_id": c.id, "priority": c.priority,
                                   "status": c.status, "category": c.category,
                                   "assigned": c.assigned_admin_user_id is not None,
                                   "hours_since_update": round(_minutes_since(c.updated_at, now) / 60, 1)}
                                  for c in priority]}
    if day is not None:
        start, end = uk_day_bounds(day)
        base = db.query(func.count(models.SupportCase.id)).filter(models.SupportCase.restaurant_id == restaurant_id)
        result["opened_on_day"] = base.filter(models.SupportCase.created_at >= start,
                                              models.SupportCase.created_at < end).scalar()
        result["resolved_on_day"] = base.filter(models.SupportCase.resolved_at >= start,
                                                models.SupportCase.resolved_at < end).scalar()
    return result


# --- Inventory -----------------------------------------------------------------------------

def inventory_summary(db: Session, restaurant_id: int) -> dict:
    items = (db.query(models.InventoryItem).filter_by(restaurant_id=restaurant_id, is_active=True)
             .order_by(models.InventoryItem.name).all())

    def row(i):
        unit = inventory.UNIT_LABELS[i.unit]
        return {"item_id": i.id, "name": i.name, "recorded_quantity": f"{inventory.fmt(i.quantity_micro)} {unit}",
                "minimum_level": f"{inventory.fmt(i.min_threshold_micro)} {unit}"}

    low = [row(i) for i in items if inventory.level_for(i.quantity_micro, i.min_threshold_micro) == inventory.LEVEL_LOW]
    out = [row(i) for i in items if inventory.level_for(i.quantity_micro, i.min_threshold_micro) == inventory.LEVEL_OUT]
    menu = db.query(models.MenuItem).filter_by(restaurant_id=restaurant_id).all()
    state = inventory.menu_availability(db, restaurant_id) if menu else {}
    unavailable = [{"name": m.name, "status": state[m.id].status} for m in menu
                   if m.id in state and state[m.id].status != inventory.AVAILABLE]
    return {"tracked_items": len(items), "low": low, "out": out, "menu_not_available": unavailable}


# --- Handoffs -------------------------------------------------------------------------------

def open_handoffs(db: Session, restaurant_id: int) -> list:
    now = _now_utc()
    rows = (db.query(models.Conversation)
            .filter(models.Conversation.restaurant_id == restaurant_id, models.Conversation.needs_attention.is_(True))
            .order_by(models.Conversation.handoff_requested_at).all())
    return [{"conversation_id": c.id, "channel": c.channel,
             "minutes_waiting": _minutes_since(c.handoff_requested_at, now) if c.handoff_requested_at else None}
            for c in rows]


# --- Recent activity -------------------------------------------------------------------------

_AUDIT_LABELS = {
    "booking.customer_changed": ("booking", "Customer changed a booking"),
    "booking.customer_cancelled": ("booking", "Customer cancelled a booking"),
    "booking.staff_updated": ("booking", "Staff updated a booking"),
    "booking.staff_deleted": ("booking", "Staff deleted a booking"),
}


def recent_activity(db: Session, restaurant_id: int, since: datetime, until: Optional[datetime] = None,
                    limit: int = ACTIVITY_LIMIT) -> list:
    """Newest first. Only ids, types and states — never free text written by
    customers or staff, so nothing here can carry instructions to the AI."""
    until = until or _now_utc() + timedelta(seconds=1)
    events = []

    def add(when, module, text, ref=None):
        events.append({"at": when, "module": module, "summary": text, "reference": ref})

    for b in (db.query(models.Booking).filter(models.Booking.restaurant_id == restaurant_id,
                                              models.Booking.created_at >= since, models.Booking.created_at < until)
              .order_by(models.Booking.created_at.desc()).limit(limit)):
        add(b.created_at, "booking", f"New booking for {b.party_size} on {b.booking_date.isoformat()} "
                                     f"at {b.booking_time.strftime('%H:%M')}", f"#{b.id}")
    for a in (db.query(models.AuditEvent).filter(models.AuditEvent.restaurant_id == restaurant_id,
                                                 models.AuditEvent.action.in_(tuple(_AUDIT_LABELS)),
                                                 models.AuditEvent.created_at >= since,
                                                 models.AuditEvent.created_at < until)
              .order_by(models.AuditEvent.created_at.desc()).limit(limit)):
        module, text = _AUDIT_LABELS[a.action]
        add(a.created_at, module, text)
    for e, o in (db.query(models.OrderStatusEvent, models.Order)
                 .join(models.Order, models.Order.id == models.OrderStatusEvent.order_id)
                 .filter(models.Order.restaurant_id == restaurant_id, models.OrderStatusEvent.created_at >= since,
                         models.OrderStatusEvent.created_at < until)
                 .order_by(models.OrderStatusEvent.created_at.desc()).limit(limit)):
        label = orders.STATUS_LABELS.get(e.to_status, e.to_status)
        add(e.created_at, "order", "New order received" if e.from_status is None else f"Order marked {label}",
            f"#{o.id}")
    for e, c in (db.query(models.SupportCaseEvent, models.SupportCase)
                 .join(models.SupportCase, models.SupportCase.id == models.SupportCaseEvent.case_id)
                 .filter(models.SupportCase.restaurant_id == restaurant_id, models.SupportCaseEvent.created_at >= since,
                         models.SupportCaseEvent.created_at < until)
                 .order_by(models.SupportCaseEvent.created_at.desc()).limit(limit)):
        if e.event_type == "status" and e.from_value is None:
            text = f"New support case ({c.priority} priority)"
        elif e.event_type == "status":
            text = f"Support case marked {support.STATUS_LABELS.get(e.to_value, e.to_value)}"
        elif e.event_type == "priority":
            text = f"Support case priority set to {e.to_value}"
        else:
            text = "Support case assigned" if e.to_value else "Support case unassigned"
        add(e.created_at, "support", text, support.reference(c))
    for m, i in (db.query(models.StockMovement, models.InventoryItem)
                 .join(models.InventoryItem, models.InventoryItem.id == models.StockMovement.inventory_item_id)
                 .filter(models.StockMovement.restaurant_id == restaurant_id, models.StockMovement.created_at >= since,
                         models.StockMovement.created_at < until)
                 .order_by(models.StockMovement.created_at.desc()).limit(limit)):
        delta = m.quantity_delta_micro
        add(m.created_at, "inventory", f"{inventory.MOVEMENT_LABELS[m.movement_type]}: {i.name} "
                                       f"{'+' if delta >= 0 else '-'}{inventory.fmt(abs(delta))} "
                                       f"{inventory.UNIT_LABELS[i.unit]}",
            f"Order #{m.order_id}" if m.order_id else None)
    for c in (db.query(models.Conversation).filter(models.Conversation.restaurant_id == restaurant_id,
                                                   models.Conversation.handoff_requested_at >= since,
                                                   models.Conversation.handoff_requested_at < until)
              .order_by(models.Conversation.handoff_requested_at.desc()).limit(limit)):
        add(c.handoff_requested_at, "handoff", "Customer asked for a member of staff", f"Conversation #{c.id}")
    events.sort(key=lambda e: e["at"], reverse=True)
    return [{**e, "at": _iso(e["at"])} for e in events[:limit]]


# --- Attention items -------------------------------------------------------------------------

def attention_items(db: Session, restaurant: models.Restaurant) -> list:
    """Each item: {"module", "severity" (high|medium), "summary", "reference"} — facts with the rule
    that flagged them; the AI turns them into recommendations."""
    rid = restaurant.id
    items = []
    live = live_orders(db, rid)
    for r in live["awaiting_acceptance"]:
        if r["minutes_in_status"] > ORDER_ACCEPT_WAIT_MINUTES:
            items.append({"module": "orders", "severity": "high", "reference": r["order_reference"],
                          "summary": f"Order {r['order_reference']} has waited {r['minutes_in_status']} minutes "
                                     f"for acceptance (rule: over {ORDER_ACCEPT_WAIT_MINUTES})."})
    for r in live["ready_for_collection"]:
        if r["minutes_in_status"] > READY_WAIT_MINUTES:
            items.append({"module": "orders", "severity": "medium", "reference": r["order_reference"],
                          "summary": f"Order {r['order_reference']} has been ready for {r['minutes_in_status']} "
                                     f"minutes without collection (rule: over {READY_WAIT_MINUTES})."})
    for c in support_summary(db, rid)["urgent_and_high"]:
        if not c["assigned"] or c["hours_since_update"] > SUPPORT_STALE_HOURS:
            why = "is unassigned" if not c["assigned"] else f"hasn't changed for {c['hours_since_update']} hours"
            items.append({"module": "support", "severity": "high" if c["priority"] == "urgent" else "medium",
                          "reference": c["reference"],
                          "summary": f"{c['priority'].capitalize()} support case {c['reference']} {why}."})
    for h in open_handoffs(db, rid):
        wait = f" for {h['minutes_waiting']} minutes" if h["minutes_waiting"] is not None else ""
        items.append({"module": "handoffs", "severity": "medium", "reference": f"Conversation #{h['conversation_id']}",
                      "summary": f"A customer has been waiting for a member of staff{wait}."})
    stock = inventory_summary(db, rid)
    for i in stock["out"]:
        items.append({"module": "inventory", "severity": "high", "reference": i["name"],
                      "summary": f"{i['name']} is recorded as out of stock ({i['recorded_quantity']})."})
    for i in stock["low"]:
        items.append({"module": "inventory", "severity": "medium", "reference": i["name"],
                      "summary": f"{i['name']} is low: {i['recorded_quantity']} recorded, minimum {i['minimum_level']}."})
    for day in booking_outlook(db, restaurant, restaurant_time.today(), BOOKING_LOOKAHEAD_DAYS):
        pct = day["percent_of_daily_capacity"]
        if pct is not None and pct >= BOOKING_PRESSURE_PERCENT:
            items.append({"module": "bookings", "severity": "medium", "reference": day["date"],
                          "summary": f"{day['weekday']} {day['date']}: {day['covers']} covers booked, {pct}% of "
                                     f"seating capacity across the whole day (not all at once)."})
    return items


# --- Dashboard overview ----------------------------------------------------------------------

def overview(db: Session, restaurant: models.Restaurant, day: date) -> dict:
    start, end = uk_day_bounds(day)
    live = live_orders(db, restaurant.id)
    return {
        "date": day.isoformat(),
        "is_today": day == restaurant_time.today(),
        "generated_at": _iso(_now_utc()),
        "timezone": "Europe/London",
        "bookings": bookings_for_day(db, restaurant, day),
        "booking_outlook": booking_outlook(db, restaurant, day, BOOKING_LOOKAHEAD_DAYS),
        "orders": orders_for_day(db, restaurant.id, day),
        "live_orders": {k: len(v) for k, v in live.items()},
        "oldest_awaiting_acceptance_minutes": max((r["minutes_in_status"] for r in live["awaiting_acceptance"]),
                                                  default=None),
        "support": {k: v for k, v in support_summary(db, restaurant.id, day).items() if k != "urgent_and_high"},
        "inventory": inventory_summary(db, restaurant.id),
        "open_handoffs": len(open_handoffs(db, restaurant.id)),
        "attention": attention_items(db, restaurant),
        "activity": recent_activity(db, restaurant.id, start, end),
        "not_available": [NOT_AVAILABLE],
    }
