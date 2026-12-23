"""
Truthful replies when the AI fails AFTER an action was saved
(Receptionist Task 17).

A customer turn can commit a real action inside llm.generate_reply() — a
booking (booking_tool), a booking change or cancellation
(booking_management) or a food order (orders) — and the final Gemini call
can still fail afterwards. Previously:

  - website widget and /chat answered "Sorry, something went wrong" (500)
    and sent NO confirmation email, staff notification or order notice,
    although the booking/order existed;
  - WhatsApp sent the customer nothing (staff were told).

So a booked customer was told it had failed, and staff weren't told on
the website channels. Now every channel does the same: if any action was
committed this turn, the customer gets a reply built only from the saved
records (reference, date, time, party size / order received), the turn is
saved with that reply, and all the usual notifications go out, exactly as
on success. When nothing was committed, behaviour is unchanged (website
error; WhatsApp gets a short "please try again" message instead of
silence, see whatsapp_processing).

The reply never claims more than the records say: no email promises, no
"accepted" orders, nothing about the part that failed.
"""

import json
from typing import Iterable, Optional

from sqlalchemy.orm import Session

from . import booking_management, models

SORRY = "Sorry, I had a problem finishing my reply, but this is saved:"


def _when(booking: models.Booking) -> str:
    return (f"{booking.booking_date.strftime('%A')} {booking.booking_date.isoformat()} at "
            f"{booking.booking_time.strftime('%H:%M')} for {booking.party_size}")


def recovery_reply(db: Session, restaurant_id: int, booking_ids: Iterable[int] = (),
                   change_event_ids: Iterable[int] = (), order_ids: Iterable[int] = ()) -> Optional[str]:
    """None when nothing was committed this turn; otherwise a plain reply
    listing exactly what was saved. Rolls back anything uncommitted first
    (e.g. a flushed-but-unsaved handoff), so only committed rows are read."""
    db.rollback()
    lines = []
    for booking_id in dict.fromkeys(booking_ids):
        booking = db.get(models.Booking, booking_id)
        if booking is not None and booking.restaurant_id == restaurant_id and booking.status == "confirmed":
            lines.append(f"- Your table is booked: reference #{booking.id}, {_when(booking)}.")
    for event_id in dict.fromkeys(change_event_ids):
        event = db.get(models.AuditEvent, event_id)
        if event is None or event.restaurant_id != restaurant_id:
            continue
        booking = db.get(models.Booking, json.loads(event.details or "{}").get("booking_id"))
        if booking is None:
            continue
        if event.action == booking_management.CANCELLED:
            lines.append(f"- Your booking #{booking.id} has been cancelled.")
        elif event.action == booking_management.CHANGED:
            lines.append(f"- Your booking #{booking.id} is now {_when(booking)}.")
    for order_id in dict.fromkeys(order_ids):
        order = db.get(models.Order, order_id)
        if order is not None and order.restaurant_id == restaurant_id:
            lines.append(f"- Your order #{order.id} has been received. The kitchen will confirm it; "
                         f"it is not paid online — please pay the restaurant when you collect.")
    if not lines:
        return None
    return "\n".join([SORRY, *lines])


def try_again_message(restaurant: models.Restaurant) -> str:
    """For a failed WhatsApp turn that saved nothing."""
    contact = f" or call us on {restaurant.phone}" if restaurant.phone else ""
    return f"Sorry, I couldn't reply just now. Please try again in a few minutes{contact}."
