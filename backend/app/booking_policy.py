"""
Restaurant online-booking policy (Receptionist Task 10).

ONE switch decides whether customers can book a table themselves through
ANY online AI channel: the website widget, the website/demo chat (/chat)
and WhatsApp. It is the restaurant's existing `booking_enabled` setting,
stored on its single widget-settings row (WidgetConfig, one per
restaurant, created with every restaurant). Before Task 10 the widget and
/chat honoured it but WhatsApp ignored it.

When it is off, the AI is offered no booking tool on that channel (so no
booking can be created) and is told plainly that online booking is not
available here (app/llm.py, rule 4) — it never reveals why.

Deliberately NOT covered:
  - bookings staff create in the admin dashboard (routers/bookings.py):
    the switch controls customer self-service, not the restaurant's own
    staff;
  - existing saved bookings: switching off never changes or cancels them.

No settings row (only possible for a restaurant created before widget
settings existed and never configured since) means booking is OFF — the
same fail-closed rule /chat already used — and is logged by id so an
operator can spot it; saving the restaurant's widget settings creates
the row.
"""

import logging

from sqlalchemy.orm import Session

from . import models

logger = logging.getLogger(__name__)


def online_booking_enabled(db: Session, restaurant_id: int) -> bool:
    row = (
        db.query(models.WidgetConfig.booking_enabled)
        .filter(models.WidgetConfig.restaurant_id == restaurant_id)
        .first()
    )
    if row is None:
        logger.warning(
            "Online booking unavailable: restaurant has no booking settings row (restaurant_id=%s)",
            restaurant_id,
        )
        return False
    return bool(row[0])
