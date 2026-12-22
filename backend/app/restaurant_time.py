"""
Restaurant-local time for the AI receptionist (Receptionist Task 6).

Restaurants operate on UK time, but servers (Railway) run on UTC, so the
server's own calendar date is wrong for an hour every night during
British Summer Time (00:00-01:00 BST is still "yesterday" in UTC). Every
receptionist decision that depends on "today" or "now" — the date the AI
is told, the availability summary, "is this booking date in the past?",
"has this time already passed today?" — must use this module, so they all
agree on the same UK calendar date.

- Europe/London via zoneinfo: GMT/BST transitions (last Sunday of March
  and October) are handled by the timezone database, never by a
  hand-written +0/+1 offset.
- _utc_now() is the ONE place that reads the real clock; tests patch it
  to a fixed UTC instant, and the conversion to UK time still runs for
  real.
- Stored audit timestamps (created_at, confirmation_sent_at, ...) stay
  naive UTC as before; this module is only for restaurant-calendar logic.
"""

from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

RESTAURANT_TIMEZONE = ZoneInfo("Europe/London")


def _utc_now() -> datetime:
    """The real clock, as an aware UTC datetime."""
    return datetime.now(timezone.utc)


def now() -> datetime:
    """Current restaurant-local time (aware, Europe/London)."""
    return _utc_now().astimezone(RESTAURANT_TIMEZONE)


def today() -> date:
    """Current restaurant-local (UK) calendar date."""
    return now().date()
