"""
Receptionist Task 16 — helpers for the onboarding-status regression and
performance tests: a varied dataset builder that exercises every onboarding
branch, and a SQL query counter / timer attached to an engine.
"""

import time
from contextlib import contextmanager
from datetime import datetime, timedelta

from sqlalchemy import event, insert

from app import models
from app.plans import PLAN_LIMITS

DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
PLANS = ("starter", "growth", "pro", "unknown_plan")
STATUSES = ("active", "trialing", "past_due", "canceled")


class QueryMeter:
    """Counts statements and sums their database execution time (cursor
    execute -> return) on one engine while active."""

    def __init__(self, engine):
        self.engine, self.count, self.db_seconds, self.statements = engine, 0, 0.0, []
        self._started = {}

    def _before(self, conn, cursor, statement, parameters, context, executemany):
        self._started[id(cursor)] = time.perf_counter()

    def _after(self, conn, cursor, statement, parameters, context, executemany):
        self.count += 1
        self.db_seconds += time.perf_counter() - self._started.pop(id(cursor), time.perf_counter())
        self.statements.append(statement.split()[0:4])

    def __enter__(self):
        event.listen(self.engine, "before_cursor_execute", self._before)
        event.listen(self.engine, "after_cursor_execute", self._after)
        return self

    def __exit__(self, *exc):
        event.remove(self.engine, "before_cursor_execute", self._before)
        event.remove(self.engine, "after_cursor_execute", self._after)


@contextmanager
def wall_clock():
    box = {}
    start = time.perf_counter()
    yield box
    box["seconds"] = time.perf_counter() - start


def build_dataset(db, count: int, *, name_prefix="Perf") -> list:
    """Inserts `count` restaurants whose onboarding data varies with the index
    so every rule branch appears many times. Returns their ids in order.

    Per index i (all deterministic):
      profile    every 7th has no map link (critical_setup_missing); every 11th
                 has seating capacity 0
      menu       i % 3 items (0 -> needs setup)
      faqs       i % 2 FAQs
      hours      i % 4: 0 none, 1 all 7 open, 2 all 7 with Sunday closed,
                 3 Sunday missing and Monday without a close time (5 of 7 usable)
      widget     i % 5: 0 none, 1 inactive no origin, 2 active no origin,
                 3 active + 1 origin, 4 inactive + 2 origins
      whatsapp   every 4th connected
      plan       i % 5 == 0 -> no subscription; else plan/status rotate
      usage      conversations this month: i % 4; last month: 2; the first
                 starter restaurant is filled exactly to its limit
    """
    now = datetime.utcnow()
    this_month = datetime(now.year, now.month, 1) + timedelta(hours=1)
    last_month = datetime(now.year, now.month, 1) - timedelta(days=3)
    restaurants = []
    for i in range(count):
        restaurants.append(dict(
            name=f"{name_prefix} {i}", address=f"{i} High St", phone=f"0100{i:05d}", email=f"r{i}@example.com",
            map_link=None if i % 7 == 0 else f"https://maps.example/{i}",
            seating_capacity=0 if i % 11 == 0 else 40))
    ids = []
    for row in restaurants:
        ids.append(db.execute(insert(models.Restaurant).values(**row).returning(models.Restaurant.id)).scalar_one())

    menu, faqs, hours, widgets, whatsapp, subs, convs = [], [], [], [], [], [], []
    filled_to_limit = False
    for i, rid in enumerate(ids):
        menu += [dict(restaurant_id=rid, category="Mains", name=f"Dish {n}", price=10.0) for n in range(i % 3)]
        faqs += [dict(restaurant_id=rid, question="Q?", answer="A.") for _ in range(i % 2)]
        kind = i % 4
        if kind:
            for d, day in enumerate(DAYS):
                if kind == 3 and day == "Sunday":
                    continue
                closed = kind == 2 and day == "Sunday"
                close = None if (kind == 3 and day == "Monday") else "22:00"
                hours.append(dict(restaurant_id=rid, day_of_week=day, is_closed=closed,
                                  open_time=None if closed else "12:00", close_time=None if closed else close))
        w = i % 5
        if w:
            widgets.append((rid, w in (2, 3), {1: 0, 2: 0, 3: 1, 4: 2}[w]))
        if i % 4 == 0:
            whatsapp.append(dict(restaurant_id=rid, phone_number_id=f"{900000000000 + rid}",
                                 display_phone_number=f"+44 7000 {rid:06d}"))
        if i % 5:
            plan = PLANS[i % len(PLANS)]
            subs.append(dict(restaurant_id=rid, plan_code=plan, status=STATUSES[(i // 2) % len(STATUSES)]))
            used = i % 4
            if plan == "starter" and not filled_to_limit:
                used, filled_to_limit = PLAN_LIMITS["starter"]["max_conversations_per_month"], True
            convs += [dict(restaurant_id=rid, public_token=f"pt-{rid}-{n}-{name_prefix}", channel="widget",
                           created_at=this_month) for n in range(used)]
            convs += [dict(restaurant_id=rid, public_token=f"old-{rid}-{n}-{name_prefix}", channel="widget",
                           created_at=last_month) for n in range(2)]
    for table, rows in ((models.MenuItem, menu), (models.FAQ, faqs), (models.OpeningHours, hours),
                        (models.WhatsAppNumber, whatsapp), (models.Subscription, subs), (models.Conversation, convs)):
        if rows:
            db.execute(insert(table), rows)
    for n, (rid, active, origins) in enumerate(widgets):
        wid = db.execute(insert(models.WidgetConfig).values(
            restaurant_id=rid, widget_key=f"wk-{rid}-{name_prefix}", is_active=active)
            .returning(models.WidgetConfig.id)).scalar_one()
        for o in range(origins):
            db.execute(insert(models.WidgetAllowedOrigin).values(widget_config_id=wid,
                                                                 origin=f"https://site{rid}-{o}.example"))
    db.commit()
    return ids
