"""
AI manager assistant (Receptionist Task 15).

Owners and managers (and platform support, read-only) ask about the
restaurant's operations. Gemini answers ONLY from read-only tools over the
restaurant's own records (app/operations.py). The assistant has NO tool
that changes anything: it can't cancel or change bookings, move orders,
change stock, reply to customers or send messages, and it is told so.
Recommendations come only from the documented attention rules and the
figures returned; it is told not to claim trends from small samples.
"""

from datetime import date, timedelta

from google.genai import types

from . import llm, models, operations, restaurant_time

MAX_ROUNDS = 4
_S = types.Schema
_DATE = _S(type="STRING", description="YYYY-MM-DD (UK calendar date). Default: today.")

DECLARATIONS = [
    types.FunctionDeclaration(
        name="daily_operations_summary",
        description="Verified figures for one UK day: bookings (confirmed, cancelled, covers vs seating capacity), "
                    "orders placed by status, live order queue, support cases, inventory alerts, open handoffs.",
        parameters=_S(type="OBJECT", properties={"date": _DATE})),
    types.FunctionDeclaration(
        name="booking_overview",
        description="Confirmed bookings and covers per day for up to 14 days from a start date, with each day's "
                    "covers as a percentage of seating capacity (a whole-day total, not people seated at once).",
        parameters=_S(type="OBJECT", properties={"start_date": _DATE, "days": _S(type="INTEGER")})),
    types.FunctionDeclaration(
        name="order_overview",
        description="Orders placed on a UK day by status, plus the live queue now: awaiting acceptance, in the "
                    "kitchen, ready for collection, with minutes in their current status.",
        parameters=_S(type="OBJECT", properties={"date": _DATE})),
    types.FunctionDeclaration(
        name="support_case_overview",
        description="Open support cases by status and priority, unassigned count, and every urgent/high case with "
                    "hours since its last change.",
        parameters=_S(type="OBJECT", properties={})),
    types.FunctionDeclaration(
        name="inventory_overview",
        description="Tracked inventory items, the items that are low or out of stock (recorded quantities), and "
                    "menu items that are sold out or may be unavailable.",
        parameters=_S(type="OBJECT", properties={})),
    types.FunctionDeclaration(
        name="recent_activity",
        description="Operational changes in the last N hours (default 24, max 72), newest first: bookings, booking "
                    "changes, order status changes, support case changes, stock movements, staff handoffs.",
        parameters=_S(type="OBJECT", properties={"hours": _S(type="INTEGER")})),
    types.FunctionDeclaration(
        name="attention_items",
        description="Things that need staff attention now, each with the rule that flagged it: slow order "
                    "acceptance, uncollected ready orders, urgent/high support cases unassigned or not updated, "
                    "waiting handoffs, low/out-of-stock items, busy upcoming booking days.",
        parameters=_S(type="OBJECT", properties={})),
]

SYSTEM_PROMPT = """You are the operations assistant for the owner and managers of {restaurant_name},
a UK restaurant. Today is {today} (UK time). Use ONLY your tools' results.

Structure every answer under these headings, leaving out any that are empty:
  Confirmed facts — figures exactly as the tools returned them.
  Missing information — anything asked for that the records don't contain.
  Estimates — only if asked, clearly labelled, with what they are based on.
  Recommendations — practical next steps based only on the facts above.

Rules:
1. Never invent or guess numbers, names, times or reasons. If it isn't in a tool result, it's missing.
2. There are NO revenue, profit or payment records (no online payments). Say so if asked; never
   estimate money.
3. You are read-only. You cannot cancel or change bookings, accept or change orders, change stock,
   reply to customers or send messages, and you must never say any of that has been done.
   Recommend that staff do it in the relevant tab (Bookings, Orders, Support, Inventory, Conversations).
4. Don't claim trends, patterns or significance from a few days or a handful of records; say the
   sample is small.
5. Stock quantities are recorded figures, not a physical count. Booking covers are whole-day totals,
   not people seated at the same time.
6. Only this restaurant exists for you."""


def _date(value, default: date) -> date:
    if not value:
        return default
    return operations.check_day(date.fromisoformat(str(value).strip()))


def _int(value, default, low, high):
    try:
        return max(low, min(int(value), high))
    except (TypeError, ValueError):
        return default


def make_handlers(db, restaurant: models.Restaurant) -> dict:
    rid = restaurant.id

    def safe(fn):
        def run(args):
            try:
                return fn(args or {})
            except ValueError as error:
                return {"status": "rejected", "reason": str(error) or "Invalid date."}
        return run

    def daily(args):
        day = _date(args.get("date"), restaurant_time.today())
        live = operations.live_orders(db, rid)
        return {"date": day.isoformat(), "timezone": "Europe/London",
                "bookings": operations.bookings_for_day(db, restaurant, day),
                "orders_placed": operations.orders_for_day(db, rid, day),
                "live_order_queue_now": {k: len(v) for k, v in live.items()},
                "support": {k: v for k, v in operations.support_summary(db, rid, day).items()
                            if k != "urgent_and_high"},
                "inventory": {k: (len(v) if isinstance(v, list) else v)
                              for k, v in operations.inventory_summary(db, rid).items()},
                "open_staff_handoffs": len(operations.open_handoffs(db, rid)),
                "not_available": operations.NOT_AVAILABLE}

    def bookings(args):
        start = _date(args.get("start_date"), restaurant_time.today())
        days = _int(args.get("days"), 7, 1, 14)
        return {"seating_capacity": restaurant.seating_capacity,
                "days": operations.booking_outlook(db, restaurant, start, days),
                "note": "Covers are whole-day totals, not people seated at once."}

    def order_view(args):
        day = _date(args.get("date"), restaurant_time.today())
        return {"orders_placed": operations.orders_for_day(db, rid, day),
                "live_queue_now": operations.live_orders(db, rid),
                "not_available": "Order values are menu-price estimates only; nothing is paid online."}

    def recent(args):
        hours = _int(args.get("hours"), 24, 1, 72)
        since = operations._now_utc() - timedelta(hours=hours)
        events = operations.recent_activity(db, rid, since)
        return {"hours": hours, "count": len(events), "events": events,
                "note": f"At most {operations.ACTIVITY_LIMIT} most recent events."}

    return {
        "daily_operations_summary": safe(daily),
        "booking_overview": safe(bookings),
        "order_overview": safe(order_view),
        "support_case_overview": safe(lambda a: operations.support_summary(db, rid)),
        "inventory_overview": safe(lambda a: operations.inventory_summary(db, rid)),
        "recent_activity": safe(recent),
        "attention_items": safe(lambda a: {"items": operations.attention_items(db, restaurant),
                                           "rules": {"order_accept_wait_minutes": operations.ORDER_ACCEPT_WAIT_MINUTES,
                                                     "ready_wait_minutes": operations.READY_WAIT_MINUTES,
                                                     "support_stale_hours": operations.SUPPORT_STALE_HOURS,
                                                     "booking_pressure_percent": operations.BOOKING_PRESSURE_PERCENT}}),
    }


def ask(db, restaurant: models.Restaurant, question: str) -> dict:
    prompt = SYSTEM_PROMPT.format(restaurant_name=restaurant.name, today=restaurant_time.today().isoformat())
    reply, called = llm.run_staff_tool_loop(prompt, question, DECLARATIONS, make_handlers(db, restaurant),
                                            max_rounds=MAX_ROUNDS, max_output_tokens=900)
    return {"reply": reply, "sources": sorted(set(called))}
