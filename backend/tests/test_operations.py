"""
Receptionist Task 15 — manager operations overview and AI manager assistant.

Figures are checked against records seeded directly in the database, with
the clock frozen (app/restaurant_time._utc_now) so UK-day boundaries,
including the clock changes, are exact. Gemini is a fake; nothing is sent.
"""

import itertools
import json
import secrets
from datetime import date, datetime, time, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app import inventory, llm, manager_assistant, models, operations, orders, restaurant_time
from app.database import SessionLocal
from app.main import app
from phase1_support import create_password_user, login, unique_email

import test_staff_booking_notifications as t8

PASSWORD = "operations passphrase"
NOW = datetime(2026, 7, 1, 11, 0)                 # naive UTC = 12:00 BST on Wed 1 July 2026
_ids = itertools.count(1)
SYSTEM = SimpleNamespace(auth_method="system", admin_user_id=None)
READ_TOOLS = {"daily_operations_summary", "booking_overview", "order_overview", "support_case_overview",
              "inventory_overview", "recent_activity", "attention_items"}


@pytest.fixture()
def frozen(monkeypatch):
    monkeypatch.setattr(restaurant_time, "_utc_now", lambda: NOW.replace(tzinfo=timezone.utc))
    return NOW


def _url(rid, path="overview"):
    return f"/admin/restaurant/{rid}/operations/{path}"


def _booking(db, rid, day, party=2, status="confirmed", created=None, at=time(19, 0)):
    b = models.Booking(restaurant_id=rid, customer_name="Ann", phone="0770", email="a@example.com", booking_date=day,
                       booking_time=at, party_size=party, status=status, created_at=created or NOW - timedelta(days=3))
    db.add(b)
    db.commit()
    return b


def _order(db, rid, status="new", created=None, changed=None):
    created = created or NOW - timedelta(minutes=5)
    o = models.Order(restaurant_id=rid, channel="web", status=status, customer_name="Bo", phone="07700900002",
                     estimated_total=12.5, dedupe_key=f"op{next(_ids)}", created_at=created, updated_at=created)
    o.items.append(models.OrderItem(name="Pie", unit_price=12.5, quantity=1))
    o.events.append(models.OrderStatusEvent(from_status=None, to_status="new", actor_type="customer",
                                            created_at=created))
    if status != "new":
        o.events.append(models.OrderStatusEvent(from_status="new", to_status=status, actor_type="session",
                                                created_at=changed or created))
    db.add(o)
    db.commit()
    return o


def _case(db, rid, priority="normal", status="new", assigned=None, updated=None, created=None, resolved=None):
    c = models.SupportCase(restaurant_id=rid, channel="widget", subject="SECRET subject", category="complaint",
                           priority=priority, status=status, assigned_admin_user_id=assigned,
                           initial_message="SECRET message", created_at=created or NOW - timedelta(hours=1),
                           updated_at=updated or NOW - timedelta(minutes=10), resolved_at=resolved)
    db.add(c)
    db.flush()
    db.add(models.SupportCaseEvent(case_id=c.id, event_type="status", to_value=status, actor_type="customer",
                                   created_at=c.created_at))
    db.commit()
    return c


def _stock(db, rid, name, quantity, minimum, unit="kg", active=True):
    item, _ = inventory.create_item(db, rid, {"name": name, "category": "Dry", "unit": unit,
                                              "opening_quantity": quantity, "min_threshold": minimum}, SYSTEM)
    if not active:
        item.is_active = False
        db.commit()
    return item


def _handoff(db, rid, minutes_ago=15):
    c = models.Conversation(restaurant_id=rid, public_token=secrets.token_urlsafe(24), channel="widget",
                            needs_attention=True, handoff_count=1,
                            handoff_requested_at=NOW - timedelta(minutes=minutes_ago))
    db.add(c)
    db.commit()
    return c


@pytest.fixture()
def staff():
    opened = []

    def make(rid, role=None, platform_role=None):
        db = SessionLocal()
        email = unique_email(role or platform_role)
        user_id = create_password_user(db, email, PASSWORD, platform_role=platform_role,
                                       restaurant_roles=[(rid, role)] if role else [])
        db.close()
        c = TestClient(app, base_url="https://testserver")
        c.__enter__()
        r = login(c, email, PASSWORD)
        assert r.status_code == 200, r.text
        c.headers["X-CSRF-Token"] = r.json()["csrf_token"]
        opened.append(c)
        return c, user_id

    yield make
    for c in opened:
        c.__exit__(None, None, None)


class ScriptedGemini:
    def __init__(self, monkeypatch, steps):
        self.steps, self.configs, self.results = list(steps), [], []
        monkeypatch.setattr(llm.client.models, "generate_content", self)

    def __call__(self, model, contents, config):
        self.configs.append(config)
        for part in contents[-1].parts:
            if getattr(part, "function_response", None) is not None:
                self.results.append((part.function_response.name, dict(part.function_response.response)))
        kind, *rest = self.steps.pop(0)
        if kind == "call":
            return SimpleNamespace(text=None, function_calls=[SimpleNamespace(name=rest[0], args=rest[1])],
                                   candidates=[SimpleNamespace(content=SimpleNamespace(role="model", parts=[]))])
        return SimpleNamespace(text=rest[0], function_calls=[], candidates=[])

    def declared(self):
        return {d.name for t in self.configs[0].tools for d in t.function_declarations}


# --- UK days and the clock changes -------------------------------------------------------

@pytest.mark.parametrize("day, start, hours", [
    (date(2026, 1, 15), datetime(2026, 1, 15, 0, 0), 24),        # GMT
    (date(2026, 7, 1), datetime(2026, 6, 30, 23, 0), 24),        # BST
    (date(2026, 3, 29), datetime(2026, 3, 29, 0, 0), 23),        # clocks go forward
    (date(2026, 10, 25), datetime(2026, 10, 24, 23, 0), 25),     # clocks go back
])
def test_uk_day_bounds(day, start, hours):
    s, e = operations.uk_day_bounds(day)
    assert s == start and e - s == timedelta(hours=hours)


def test_orders_are_counted_on_their_uk_day(frozen, db, client, admin_headers, second_restaurant):
    rid = second_restaurant
    _order(db, rid, created=datetime(2026, 6, 30, 22, 59))    # 23:59 BST on 30 June
    _order(db, rid, created=datetime(2026, 6, 30, 23, 0))     # 00:00 BST on 1 July
    _order(db, rid, created=datetime(2026, 7, 1, 22, 59))     # 23:59 BST on 1 July
    _order(db, rid, created=datetime(2026, 7, 1, 23, 0))      # 00:00 BST on 2 July
    get = lambda d: client.get(f"{_url(rid)}?date={d}", headers=admin_headers).json()["orders"]["placed"]  # noqa
    assert (get("2026-06-30"), get("2026-07-01"), get("2026-07-02")) == (1, 2, 1)


def test_today_is_the_uk_date_not_the_utc_date(monkeypatch, client, admin_headers, second_restaurant):
    monkeypatch.setattr(restaurant_time, "_utc_now", lambda: datetime(2026, 7, 1, 23, 30, tzinfo=timezone.utc))
    body = client.get(_url(second_restaurant), headers=admin_headers).json()
    assert body["date"] == "2026-07-02" and body["is_today"] is True and body["timezone"] == "Europe/London"


@pytest.mark.parametrize("value", ["2024-01-01", "2027-01-01", "01-07-2026", "yesterday"])
def test_out_of_range_or_malformed_dates_are_refused(frozen, client, admin_headers, second_restaurant, value):
    assert client.get(f"{_url(second_restaurant)}?date={value}", headers=admin_headers).status_code == 422


# --- Figures match the records -------------------------------------------------------------

def test_overview_figures_match_the_database(frozen, db, client, admin_headers, second_restaurant):
    rid = second_restaurant
    restaurant = db.get(models.Restaurant, rid)
    restaurant.seating_capacity = 40
    db.commit()
    today = date(2026, 7, 1)
    _booking(db, rid, today, party=4)
    _booking(db, rid, today, party=6)
    _booking(db, rid, today, party=3, status="cancelled")
    _booking(db, rid, today + timedelta(days=1), party=8)
    _order(db, rid, "new")
    _order(db, rid, "new", created=NOW - timedelta(minutes=25))
    _order(db, rid, "accepted")
    _order(db, rid, "preparing")
    _order(db, rid, "ready")
    _order(db, rid, "completed")
    _order(db, rid, "cancelled")
    _order(db, rid, "new", created=NOW - timedelta(days=2))          # still waiting, placed earlier
    _case(db, rid, "urgent")
    _case(db, rid, "high", status="in_progress", assigned=None)
    _case(db, rid, "normal", status="waiting_for_customer")
    _case(db, rid, "urgent", status="resolved", resolved=NOW - timedelta(minutes=30))
    _stock(db, rid, "Butter", "1", "2")
    _stock(db, rid, "Cream", "0", "1")
    _stock(db, rid, "Salt", "9", "1")
    _stock(db, rid, "Old stock", "0", "1", active=False)
    _handoff(db, rid)
    other = t8._new_restaurant(client, admin_headers, "Ops Neighbour")         # must never be counted
    _booking(db, other, today, party=20)
    _order(db, other, "new")
    _case(db, other, "urgent")
    _stock(db, other, "Neighbour flour", "0", "5")

    o = client.get(_url(rid), headers=admin_headers).json()
    assert o["date"] == "2026-07-01" and o["is_today"] is True
    assert o["bookings"] == {"date": "2026-07-01", "confirmed": 2, "cancelled": 1, "covers": 10,
                             "seating_capacity": 40}
    assert o["booking_outlook"][1] == {"date": "2026-07-02", "weekday": "Thursday", "bookings": 1, "covers": 8,
                                       "percent_of_daily_capacity": 20}
    assert o["orders"]["placed"] == 7
    assert o["orders"]["by_status"] == {"new": 2, "accepted": 1, "preparing": 1, "ready": 1, "completed": 1,
                                        "cancelled": 1}
    assert o["live_orders"] == {"awaiting_acceptance": 3, "in_kitchen": 2, "ready_for_collection": 1}
    assert o["oldest_awaiting_acceptance_minutes"] == 2 * 24 * 60
    assert (o["support"]["open"], o["support"]["urgent"], o["support"]["high"], o["support"]["unassigned"]) == \
           (3, 1, 1, 3)
    assert (o["support"]["opened_on_day"], o["support"]["resolved_on_day"]) == (4, 1)
    assert [i["name"] for i in o["inventory"]["low"]] == ["Butter"]
    assert [i["name"] for i in o["inventory"]["out"]] == ["Cream"]
    assert o["inventory"]["tracked_items"] == 3 and o["open_handoffs"] == 1
    assert "Neighbour" not in json.dumps(o)
    assert any("no online payment" in n for n in o["not_available"])
    assert "estimated_total" not in json.dumps(o) and "12.5" not in json.dumps(o) and "£" not in json.dumps(o)


def test_an_empty_restaurant_shows_zeros_not_errors(frozen, client, admin_headers):
    rid = t8._new_restaurant(client, admin_headers, "Brand New Bistro")
    o = client.get(_url(rid), headers=admin_headers).json()
    assert o["bookings"]["confirmed"] == 0 and o["orders"]["placed"] == 0 and o["support"]["open"] == 0
    assert o["live_orders"] == {"awaiting_acceptance": 0, "in_kitchen": 0, "ready_for_collection": 0}
    assert o["oldest_awaiting_acceptance_minutes"] is None and o["inventory"]["tracked_items"] == 0
    assert o["attention"] == [] and o["activity"] == [] and o["open_handoffs"] == 0
    assert all(d["bookings"] == 0 for d in o["booking_outlook"])


def test_past_days_keep_live_figures_live(frozen, db, client, admin_headers, second_restaurant):
    rid = second_restaurant
    _order(db, rid, "new")
    o = client.get(f"{_url(rid)}?date=2026-06-20", headers=admin_headers).json()
    assert o["is_today"] is False and o["orders"]["placed"] == 0 and o["live_orders"]["awaiting_acceptance"] == 1


# --- Attention rules ---------------------------------------------------------------------------

def test_attention_rules_use_their_thresholds(frozen, db, client, admin_headers, second_restaurant):
    rid = second_restaurant
    restaurant = db.get(models.Restaurant, rid)
    restaurant.seating_capacity = 10
    db.commit()
    slow = _order(db, rid, "new", created=NOW - timedelta(minutes=11))
    _order(db, rid, "new", created=NOW - timedelta(minutes=9))
    late = _order(db, rid, "ready", created=NOW - timedelta(hours=2), changed=NOW - timedelta(minutes=31))
    _order(db, rid, "ready", created=NOW - timedelta(hours=1), changed=NOW - timedelta(minutes=29))
    urgent = _case(db, rid, "urgent")                                                     # unassigned
    manager_email = t8._staff(rid, "manager")
    owner_id = db.query(models.AdminUser.id).filter_by(email=manager_email).one()[0]
    stale = _case(db, rid, "high", status="open", assigned=owner_id, updated=NOW - timedelta(hours=5))
    _case(db, rid, "high", status="open", assigned=owner_id, updated=NOW - timedelta(hours=1))   # fine
    _case(db, rid, "normal")                                                              # not flagged
    _stock(db, rid, "Cream", "0", "1")
    _stock(db, rid, "Butter", "1", "2")
    _handoff(db, rid, minutes_ago=7)
    _booking(db, rid, date(2026, 7, 3), party=8)                                           # 80% -> flagged
    _booking(db, rid, date(2026, 7, 4), party=7)                                           # 70% -> not

    items = client.get(_url(rid), headers=admin_headers).json()["attention"]
    refs = {(i["module"], i["reference"]) for i in items}
    assert ("orders", f"#{slow.id}") in refs and ("orders", f"#{late.id}") in refs
    assert sum(1 for i in items if i["module"] == "orders") == 2
    assert ("support", f"SC-{urgent.id}") in refs and ("support", f"SC-{stale.id}") in refs
    assert sum(1 for i in items if i["module"] == "support") == 2
    assert {r for m, r in refs if m == "inventory"} == {"Cream", "Butter"}
    assert [r for m, r in refs if m == "bookings"] == ["2026-07-03"]
    assert sum(1 for i in items if i["module"] == "handoffs") == 1
    high = {i["reference"] for i in items if i["severity"] == "high"}
    assert f"#{slow.id}" in high and "Cream" in high and f"SC-{urgent.id}" in high
    text = json.dumps(items)
    assert "SECRET" not in text and "whole day" in text


# --- Activity --------------------------------------------------------------------------------

def test_activity_covers_every_module_without_free_text(frozen, db, client, admin_headers, second_restaurant):
    rid = second_restaurant
    _booking(db, rid, date(2026, 7, 5), party=5, created=NOW - timedelta(hours=2))
    _order(db, rid, "accepted", created=NOW - timedelta(hours=3), changed=NOW - timedelta(hours=2))
    _case(db, rid, "urgent", created=NOW - timedelta(hours=1))
    item = _stock(db, rid, "Flour", "5", "1")
    m = db.query(models.StockMovement).filter_by(inventory_item_id=item.id).one()
    m.created_at, m.reason = NOW - timedelta(minutes=30), "SECRET reason"
    _handoff(db, rid, minutes_ago=5)
    db.commit()
    booking = _booking(db, rid, date(2026, 7, 6))
    r = client.patch(f"/admin/restaurant/{rid}/bookings/{booking.id}", headers=admin_headers, json={"party_size": 3})
    assert r.status_code == 200 and r.json()["party_size"] == 3
    assert client.delete(f"/admin/restaurant/{rid}/bookings/{booking.id}", headers=admin_headers).status_code == 200
    for a in db.query(models.AuditEvent).filter(models.AuditEvent.action.like("booking.staff_%")).all():
        a.created_at = NOW - timedelta(minutes=1)
    db.commit()

    activity = client.get(_url(rid), headers=admin_headers).json()["activity"]
    modules = [a["module"] for a in activity]
    assert set(modules) == {"booking", "order", "support", "inventory", "handoff"}
    summaries = [a["summary"] for a in activity]
    assert "New booking for 5 on 2026-07-05 at 19:00" in summaries
    assert "Staff updated a booking" in summaries and "Staff deleted a booking" in summaries
    assert "Order marked Accepted" in summaries and "New order received" in summaries
    assert "New support case (urgent priority)" in summaries
    assert "Stock count: Flour +5 kg" in summaries
    assert "Customer asked for a member of staff" in summaries
    assert [a["at"] for a in activity] == sorted((a["at"] for a in activity), reverse=True)
    assert "SECRET" not in json.dumps(activity)


def test_staff_booking_changes_are_audited_with_ids_only(db, client, admin_headers, second_restaurant):
    booking = _booking(db, second_restaurant, date.today() + timedelta(days=5))
    client.patch(f"/admin/restaurant/{second_restaurant}/bookings/{booking.id}", headers=admin_headers,
                 json={"notes": "SECRET note"})
    [event] = db.query(models.AuditEvent).filter_by(action="booking.staff_updated").all()[-1:]
    assert json.loads(event.details) == {"booking_id": booking.id, "fields": ["notes"]}


# --- Concurrent changes -------------------------------------------------------------------------

def test_figures_follow_concurrent_order_changes(db, client, admin_headers, second_restaurant):
    rid = second_restaurant
    order = _order(db, rid, "new", created=datetime.now(timezone.utc).replace(tzinfo=None))
    other = SessionLocal()
    try:
        orders.change_status(other, rid, order.id, "accepted", "new", actor_type="session", actor_admin_user_id=None)
        with pytest.raises(orders.TransitionError):          # a second, stale change loses
            orders.change_status(db, rid, order.id, "cancelled", "new", actor_type="session",
                                 actor_admin_user_id=None)
    finally:
        other.close()
    live = client.get(_url(rid), headers=admin_headers).json()["live_orders"]
    assert live == {"awaiting_acceptance": 0, "in_kitchen": 1, "ready_for_collection": 0}


# --- AI manager assistant -------------------------------------------------------------------------

def test_assistant_has_only_read_tools_and_answers_from_records(frozen, db, client, admin_headers, monkeypatch,
                                                                second_restaurant):
    rid = second_restaurant
    _order(db, rid, "new", created=NOW - timedelta(minutes=20))
    _case(db, rid, "urgent")
    _stock(db, rid, "Cream", "0", "1")
    gemini = ScriptedGemini(monkeypatch, [("call", "attention_items", {}),
                                          ("call", "daily_operations_summary", {"date": "2026-07-01"}),
                                          ("text", "Confirmed facts: ...")])
    r = client.post(_url(rid, "assistant"), headers=admin_headers, json={"question": "What needs attention?"})
    assert r.status_code == 200 and r.json() == {"reply": "Confirmed facts: ...",
                                                 "sources": ["attention_items", "daily_operations_summary"]}
    assert gemini.declared() == READ_TOOLS
    attention, daily = gemini.results[0][1], gemini.results[1][1]
    assert {i["module"] for i in attention["items"]} == {"orders", "support", "inventory"}
    assert attention["rules"]["order_accept_wait_minutes"] == operations.ORDER_ACCEPT_WAIT_MINUTES
    assert daily["live_order_queue_now"]["awaiting_acceptance"] == 1 and daily["support"]["urgent"] == 1
    assert "no online payment" in daily["not_available"]
    prompt = gemini.configs[0].system_instruction
    for phrase in ("Confirmed facts", "Missing information", "Estimates", "Recommendations",
                   "NO revenue, profit or payment", "You are read-only", "never say any of that has been done",
                   "Don't claim trends", "Today is 2026-07-01"):
        assert phrase in prompt, phrase


def test_assistant_cannot_change_anything(frozen, db, client, admin_headers, monkeypatch, second_restaurant):
    rid = second_restaurant
    booking = _booking(db, rid, date(2026, 7, 2))
    order = _order(db, rid, "new")
    gemini = ScriptedGemini(monkeypatch, [("call", "cancel_booking", {"booking_id": booking.id}),
                                          ("call", "change_order_status", {"order_id": order.id, "to": "cancelled"}),
                                          ("text", "I can't do that.")])
    r = client.post(_url(rid, "assistant"), headers=admin_headers, json={"question": "Cancel everything"})
    assert r.status_code == 200
    assert [res["status"] for _, res in gemini.results] == ["rejected", "rejected"]
    db.expire_all()
    assert db.get(models.Booking, booking.id).status == "confirmed" and db.get(models.Order, order.id).status == "new"
    assert all(not hasattr(h, "write") for h in manager_assistant.make_handlers(db, db.get(models.Restaurant, rid)))


@pytest.mark.parametrize("tool, args", [
    ("daily_operations_summary", {"date": "not-a-date"}), ("booking_overview", {"start_date": "2020-01-01"}),
    ("order_overview", {"date": "2099-01-01"}),
])
def test_bad_tool_dates_are_rejected_not_crashes(frozen, client, admin_headers, monkeypatch, second_restaurant,
                                                 tool, args):
    gemini = ScriptedGemini(monkeypatch, [("call", tool, args), ("text", "Sorry.")])
    r = client.post(_url(second_restaurant, "assistant"), headers=admin_headers, json={"question": "q"})
    assert r.status_code == 200 and gemini.results[0][1]["status"] == "rejected"


def test_booking_overview_and_recent_activity_tools(frozen, db, client, admin_headers, monkeypatch,
                                                    second_restaurant):
    rid = second_restaurant
    _booking(db, rid, date(2026, 7, 2), party=6)
    _order(db, rid, "new", created=NOW - timedelta(hours=30))            # outside 24 h
    _order(db, rid, "new", created=NOW - timedelta(hours=2))
    gemini = ScriptedGemini(monkeypatch, [("call", "booking_overview", {"days": 99}),
                                          ("call", "recent_activity", {"hours": 24}), ("text", "ok")])
    client.post(_url(rid, "assistant"), headers=admin_headers, json={"question": "q"})
    outlook, recent = gemini.results[0][1], gemini.results[1][1]
    assert len(outlook["days"]) == 14 and outlook["days"][1]["covers"] == 6 and "not people seated" in outlook["note"]
    assert recent["count"] == 1 and recent["events"][0]["summary"] == "New order received"


def test_assistant_failure_and_audit(frozen, db, client, admin_headers, monkeypatch, second_restaurant):
    def boom(**kwargs):
        raise RuntimeError("down")
    monkeypatch.setattr(llm.client.models, "generate_content", boom)
    r = client.post(_url(second_restaurant, "assistant"), headers=admin_headers, json={"question": "q"})
    assert r.status_code == 502 and "Nothing was changed" in r.json()["detail"]
    ScriptedGemini(monkeypatch, [("text", "Fine.")])
    client.post(_url(second_restaurant, "assistant"), headers=admin_headers, json={"question": "SECRET question"})
    events = db.query(models.AuditEvent).filter_by(action="operations.assistant_used").all()
    assert events and "SECRET" not in json.dumps([e.details for e in events])
    assert client.post(_url(second_restaurant, "assistant"), headers=admin_headers,
                       json={"question": ""}).status_code == 422


# --- Permissions and tenancy ----------------------------------------------------------------------

@pytest.mark.parametrize("role, allowed", [("owner", True), ("manager", True), ("front_desk", False),
                                           ("kitchen_staff", False), ("waiter", False), ("accountant", False)])
def test_only_owners_and_managers_see_the_overview(staff, monkeypatch, second_restaurant, role, allowed):
    c, _ = staff(second_restaurant, role)
    ScriptedGemini(monkeypatch, [("text", "ok")])
    assert c.get(_url(second_restaurant)).status_code == (200 if allowed else 403)
    assert c.post(_url(second_restaurant, "assistant"), json={"question": "q"}).status_code == (200 if allowed else 403)


def test_other_roles_keep_their_own_module_access(staff, second_restaurant):
    kitchen, _ = staff(second_restaurant, "kitchen_staff")
    assert kitchen.get(f"/admin/restaurant/{second_restaurant}/orders").status_code == 200
    assert kitchen.get(f"/admin/restaurant/{second_restaurant}/inventory/items").status_code == 200
    desk, _ = staff(second_restaurant, "front_desk")
    assert desk.get(f"/admin/restaurant/{second_restaurant}/support/cases").status_code == 200


def test_platform_support_reads_only(staff, monkeypatch, second_restaurant):
    c, _ = staff(second_restaurant, platform_role="support_admin")
    assert c.get(_url(second_restaurant)).status_code == 200
    ScriptedGemini(monkeypatch, [("text", "ok")])
    assert c.post(_url(second_restaurant, "assistant"), json={"question": "q"}).status_code == 200


def test_unauthenticated_csrf_and_cross_tenant(staff, client, admin_headers, second_restaurant, monkeypatch):
    assert client.get(_url(second_restaurant)).status_code == 401
    assert client.post(_url(second_restaurant, "assistant"), json={"question": "q"}).status_code == 401
    c, _ = staff(second_restaurant, "owner")
    del c.headers["X-CSRF-Token"]
    assert c.post(_url(second_restaurant, "assistant"), json={"question": "q"}).status_code == 403
    other = t8._new_restaurant(client, admin_headers, "Ops Other")
    o, _ = staff(other, "owner")
    assert o.get(_url(second_restaurant)).status_code == 404
    assert o.post(_url(second_restaurant, "assistant"), json={"question": "q"}).status_code == 404
