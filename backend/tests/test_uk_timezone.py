"""
Receptionist Task 6 — the AI receptionist uses UK restaurant time
(Europe/London) everywhere "today" or "now" matters, never the server's
UTC date.

The real clock is replaced at its single source (app.restaurant_time._utc_now)
with fixed UTC instants; the conversion to UK time still runs for real
through zoneinfo, so GMT/BST transitions are exercised genuinely.

Reference instants (2027 transitions: BST starts Sun 28 Mar 01:00 UTC,
ends Sun 31 Oct 01:00 UTC):
  - 2027-07-15 23:30 UTC = 2027-07-16 00:30 BST  -> UK date is a day AHEAD of UTC
  - 2027-01-15 23:30 UTC = 2027-01-15 23:30 GMT  -> same date (winter)
"""

from datetime import date, datetime, time, timedelta, timezone

import pytest
from pydantic import ValidationError

from app import booking, knowledge, models, restaurant_time, schemas
from app.booking import BookingConflictError, create_booking


def _freeze_utc(monkeypatch, *args):
    instant = datetime(*args, tzinfo=timezone.utc)
    monkeypatch.setattr(restaurant_time, "_utc_now", lambda: instant)
    return instant


def _booking(day, at=time(13, 0), tag="tz", **overrides):
    data = dict(customer_name="Timezone Test", phone=f"0700 {tag}", email=f"{tag}@example.com",
                booking_date=day, booking_time=at, party_size=2)
    data.update(overrides)
    return schemas.BookingCreate(**data)


@pytest.fixture()
def open_restaurant(db):
    """A restaurant open every day 00:00-23:59 with plenty of seats, so
    only the date/time rules under test can reject a booking."""
    r = models.Restaurant(name="Clock Test Bistro", address="1 Clock St", phone="0100",
                          email="clock@example.com", seating_capacity=500)
    db.add(r)
    db.flush()
    for day in ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"):
        db.add(models.OpeningHours(restaurant_id=r.id, day_of_week=day,
                                   open_time="00:00", close_time="23:59", is_closed=False))
    db.commit()
    return r


# --- The clock itself ---------------------------------------------------------

@pytest.mark.parametrize("utc, uk_date, uk_time, zone", [
    ((2027, 7, 15, 23, 30), date(2027, 7, 16), time(0, 30), "BST"),    # summer: UK a day ahead of UTC
    ((2027, 7, 15, 22, 59), date(2027, 7, 15), time(23, 59), "BST"),   # one minute before UK midnight
    ((2027, 7, 15, 23, 0), date(2027, 7, 16), time(0, 0), "BST"),     # exactly UK midnight
    ((2027, 1, 15, 23, 30), date(2027, 1, 15), time(23, 30), "GMT"),   # winter: same as UTC
    ((2027, 1, 16, 0, 0), date(2027, 1, 16), time(0, 0), "GMT"),
])
def test_uk_date_and_time_follow_europe_london(monkeypatch, utc, uk_date, uk_time, zone):
    _freeze_utc(monkeypatch, *utc)
    now = restaurant_time.now()
    assert restaurant_time.today() == uk_date
    assert now.time().replace(second=0, microsecond=0) == uk_time
    assert now.tzname() == zone


@pytest.mark.parametrize("utc, zone, offset_hours", [
    ((2027, 3, 28, 0, 59), "GMT", 0),     # spring forward: last minute of GMT
    ((2027, 3, 28, 1, 0), "BST", 1),      # 01:00 GMT becomes 02:00 BST
    ((2027, 10, 31, 0, 59), "BST", 1),    # fall back: last minute of BST (01:59 BST)
    ((2027, 10, 31, 1, 0), "GMT", 0),     # 02:00 BST becomes 01:00 GMT
])
def test_daylight_saving_transitions(monkeypatch, utc, zone, offset_hours):
    _freeze_utc(monkeypatch, *utc)
    now = restaurant_time.now()
    assert now.tzname() == zone
    assert now.utcoffset() == timedelta(hours=offset_hours)


def test_booking_module_uses_the_same_clock(monkeypatch):
    _freeze_utc(monkeypatch, 2027, 7, 15, 23, 30)
    assert booking._current_restaurant_time() == restaurant_time.now()
    assert booking.RESTAURANT_TIMEZONE is restaurant_time.RESTAURANT_TIMEZONE


# --- Booking date validation (schemas) around midnight ---------------------------

def test_after_uk_midnight_in_summer_yesterday_is_rejected_even_though_utc_has_not_moved(monkeypatch):
    """00:30 BST on 16 July: the UK date is the 16th but UTC is still the
    15th. A booking for the 15th is in the past for the restaurant."""
    _freeze_utc(monkeypatch, 2027, 7, 15, 23, 30)
    with pytest.raises(ValidationError, match="cannot be in the past"):
        _booking(date(2027, 7, 15))
    assert _booking(date(2027, 7, 16)).booking_date == date(2027, 7, 16)   # UK today: allowed


def test_just_before_uk_midnight_today_is_still_valid(monkeypatch):
    _freeze_utc(monkeypatch, 2027, 7, 15, 22, 59)          # 23:59 BST on the 15th
    assert _booking(date(2027, 7, 15)).booking_date == date(2027, 7, 15)
    with pytest.raises(ValidationError, match="cannot be in the past"):
        _booking(date(2027, 7, 14))


def test_winter_midnight_matches_utc(monkeypatch):
    _freeze_utc(monkeypatch, 2027, 1, 15, 23, 59)          # 23:59 GMT on the 15th
    assert _booking(date(2027, 1, 15)).booking_date == date(2027, 1, 15)
    _freeze_utc(monkeypatch, 2027, 1, 16, 0, 0)            # 00:00 GMT on the 16th
    with pytest.raises(ValidationError, match="cannot be in the past"):
        _booking(date(2027, 1, 15))


def test_advance_limit_is_counted_from_the_uk_date(monkeypatch):
    _freeze_utc(monkeypatch, 2027, 7, 15, 23, 30)          # UK date: 16 July 2027
    limit = date(2027, 7, 16) + timedelta(days=schemas.BOOKING_MAX_ADVANCE_DAYS)
    assert _booking(limit).booking_date == limit
    with pytest.raises(ValidationError, match="more than"):
        _booking(limit + timedelta(days=1))


def test_admin_booking_update_uses_the_same_uk_date(monkeypatch):
    _freeze_utc(monkeypatch, 2027, 7, 15, 23, 30)
    with pytest.raises(ValidationError, match="cannot be in the past"):
        schemas.BookingUpdate(booking_date=date(2027, 7, 15))
    assert schemas.BookingUpdate(booking_date=date(2027, 7, 16)).booking_date == date(2027, 7, 16)


# --- Past-time rejection (booking.py) on the UK clock -----------------------------

def test_past_time_today_is_rejected_after_uk_midnight(db, monkeypatch, open_restaurant):
    _freeze_utc(monkeypatch, 2027, 7, 15, 23, 30)          # 00:30 BST, 16 July
    with pytest.raises(BookingConflictError, match="already passed"):
        create_booking(db, open_restaurant, _booking(date(2027, 7, 16), time(0, 15), tag="past-0015"))
    made = create_booking(db, open_restaurant, _booking(date(2027, 7, 16), time(0, 45), tag="future-0045"))
    assert made.booking_date == date(2027, 7, 16) and made.booking_time == time(0, 45)


def test_evening_uk_time_is_judged_in_bst_not_utc(db, monkeypatch, open_restaurant):
    """19:30 UTC = 20:30 BST. A 20:15 booking is already past in the UK
    (on a UTC clock it would wrongly look 45 minutes away)."""
    _freeze_utc(monkeypatch, 2027, 7, 15, 19, 30)
    with pytest.raises(BookingConflictError, match="already passed"):
        create_booking(db, open_restaurant, _booking(date(2027, 7, 15), time(20, 15), tag="bst-2015"))
    assert create_booking(db, open_restaurant, _booking(date(2027, 7, 15), time(21, 0), tag="bst-2100")).id


def test_tomorrow_is_never_affected_by_the_time_of_day(db, monkeypatch, open_restaurant):
    _freeze_utc(monkeypatch, 2027, 7, 15, 22, 58)          # 23:58 BST
    made = create_booking(db, open_restaurant, _booking(date(2027, 7, 16), time(0, 1), tag="tomorrow-0001"))
    assert made.booking_date == date(2027, 7, 16)


def test_booking_on_the_spring_forward_day(db, monkeypatch, open_restaurant):
    _freeze_utc(monkeypatch, 2027, 3, 28, 1, 30)           # 02:30 BST, 28 March (clocks just went forward)
    with pytest.raises(BookingConflictError, match="already passed"):
        create_booking(db, open_restaurant, _booking(date(2027, 3, 28), time(2, 15), tag="spring-0215"))
    assert create_booking(db, open_restaurant, _booking(date(2027, 3, 28), time(2, 45), tag="spring-0245")).id


def test_booking_on_the_fall_back_day(db, monkeypatch, open_restaurant):
    _freeze_utc(monkeypatch, 2027, 10, 31, 1, 30)          # 01:30 GMT, 31 Oct (second 01:xx of the night)
    with pytest.raises(BookingConflictError, match="already passed"):
        create_booking(db, open_restaurant, _booking(date(2027, 10, 31), time(1, 15), tag="autumn-0115"))
    assert create_booking(db, open_restaurant, _booking(date(2027, 10, 31), time(1, 45), tag="autumn-0145")).id


def test_stored_booking_values_are_exactly_what_was_requested(db, monkeypatch, open_restaurant):
    """No timezone conversion is applied to what is stored: the booking
    keeps the customer's UK wall-clock date and time."""
    _freeze_utc(monkeypatch, 2027, 7, 15, 23, 30)
    made = create_booking(db, open_restaurant, _booking(date(2027, 7, 20), time(19, 30), tag="stored"))
    db.expire_all()
    stored = db.get(models.Booking, made.id)
    assert (stored.booking_date, stored.booking_time) == (date(2027, 7, 20), time(19, 30))


# --- What the AI is told (knowledge.py) -------------------------------------------

def test_ai_context_has_the_uk_date_time_and_tomorrow_after_uk_midnight(db, monkeypatch, open_restaurant):
    _freeze_utc(monkeypatch, 2027, 7, 15, 23, 30)          # 00:30 BST, Friday 16 July 2027
    context = knowledge.build_restaurant_context(db, open_restaurant.id)
    assert "CURRENT DATE: 2027-07-16 (Friday)" in context
    assert "CURRENT TIME: 00:30 UK time (BST)" in context
    assert "TOMORROW: 2027-07-17 (Saturday)" in context
    assert "2027-07-15" not in context                     # the UTC date never appears


def test_ai_context_in_winter_says_gmt(db, monkeypatch, open_restaurant):
    _freeze_utc(monkeypatch, 2027, 1, 15, 23, 30)          # 23:30 GMT, Friday 15 January 2027
    context = knowledge.build_restaurant_context(db, open_restaurant.id)
    assert "CURRENT DATE: 2027-01-15 (Friday)" in context
    assert "CURRENT TIME: 23:30 UK time (GMT)" in context
    assert "TOMORROW: 2027-01-16 (Saturday)" in context


def test_ai_context_lists_the_next_seven_uk_dates_for_weekday_names(db, monkeypatch, open_restaurant):
    """'today', 'tomorrow' and 'Friday' all resolve from the same list of
    UK dates — the availability summary starts on the UK date."""
    _freeze_utc(monkeypatch, 2027, 7, 15, 23, 30)          # UK: Friday 16 July
    context = knowledge.build_restaurant_context(db, open_restaurant.id)
    expected = [date(2027, 7, 16) + timedelta(days=i) for i in range(knowledge.AVAILABILITY_SUMMARY_DAYS)]
    for day in expected:
        assert f"  {day.isoformat()} ({day.strftime('%A')}): Open" in context
    assert "  2027-07-23 (Friday)" not in context          # 8th day is outside the window
    assert "confirm the exact date" in context              # ambiguity guidance ("next Friday")


def test_availability_counts_only_uk_today_onwards(db, monkeypatch, open_restaurant):
    _freeze_utc(monkeypatch, 2027, 7, 14, 12, 0)
    create_booking(db, open_restaurant, _booking(date(2027, 7, 15), time(20, 0), tag="avail-15", party_size=7))
    create_booking(db, open_restaurant, _booking(date(2027, 7, 16), time(20, 0), tag="avail-16", party_size=5))
    _freeze_utc(monkeypatch, 2027, 7, 15, 23, 30)          # now UK 16 July: the 15th is yesterday
    context = knowledge.build_restaurant_context(db, open_restaurant.id)
    assert "2027-07-16 (Friday): Open 00:00-23:59. 5 of 500 seats" in context
    assert "7 of 500" not in context


# --- End to end: the AI books "tomorrow" just after UK midnight --------------------

def test_chat_booking_just_after_uk_midnight_uses_the_uk_calendar(client, admin_headers, monkeypatch, db):
    """At 00:30 BST the model is told today is the 16th; a booking it
    makes for 'tomorrow' (the 17th) succeeds, and one for the UTC date
    (the 15th) is rejected as past."""
    from types import SimpleNamespace
    from app import config, llm

    # Created through the real platform endpoint, which also provisions its
    # subscription and widget settings (bookings enabled by default).
    created = client.post("/admin/platform/restaurants", headers=admin_headers, json={
        "name": "Midnight Chat Bistro", "address": "1 Late St", "phone": "0100", "email": "late@example.com"})
    assert created.status_code in (200, 201), created.text
    r = db.get(models.Restaurant, created.json()["restaurant"]["id"])
    r.seating_capacity = 50
    db.query(models.OpeningHours).filter_by(restaurant_id=r.id).delete()
    for day in ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"):
        db.add(models.OpeningHours(restaurant_id=r.id, day_of_week=day, open_time="12:00",
                                   close_time="22:00", is_closed=False))
    db.commit()
    monkeypatch.setattr(config, "DEMO_CHAT_RESTAURANT_ID", r.id)
    _freeze_utc(monkeypatch, 2027, 7, 15, 23, 30)

    def run(booking_date):
        seen = {}

        def fake(model, contents, config):
            seen.setdefault("system", config.system_instruction)
            if "result" not in seen:
                seen["result"] = True
                call = SimpleNamespace(name="create_booking", args={
                    "customer_name": "Night Owl", "phone": f"0700 {booking_date}", "email": "owl@example.com",
                    "booking_date": booking_date, "booking_time": "19:00", "party_size": 2})
                return SimpleNamespace(text=None, function_calls=[call],
                                       candidates=[SimpleNamespace(content=SimpleNamespace(role="model", parts=[]))])
            seen["tool_result"] = dict(contents[-1].parts[0].function_response.response)
            return SimpleNamespace(text="Done.", function_calls=[],
                                   candidates=[SimpleNamespace(content=SimpleNamespace(role="model", parts=[]))])

        monkeypatch.setattr(llm.client.models, "generate_content", fake)
        assert client.post("/chat", json={"message": "Table for 2 tomorrow at 7pm"}).status_code == 200
        return seen

    tomorrow = run("2027-07-17")
    assert "CURRENT DATE: 2027-07-16 (Friday)" in tomorrow["system"]
    assert tomorrow["tool_result"]["status"] == "confirmed"
    assert tomorrow["tool_result"]["booking_date"] == "2027-07-17"

    utc_date = run("2027-07-15")
    assert utc_date["tool_result"]["status"] == "rejected"
    assert "past" in utc_date["tool_result"]["reason"]
    db.expire_all()
    assert db.query(models.Booking).filter_by(restaurant_id=r.id, booking_date=date(2027, 7, 15)).count() == 0
