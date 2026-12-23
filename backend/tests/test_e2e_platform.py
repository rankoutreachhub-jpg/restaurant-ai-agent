"""
Receptionist Task 17 — end-to-end business workflows across the whole
platform, through the real HTTP API, real staff sessions (password login +
CSRF), the real customer channels (website widget, /chat, WhatsApp webhook
processing) and the real background notification tasks.

Fakes only at the edges: Gemini (scripted tool calls), the WhatsApp Send
API (recorded) and the final email send (recorded outbox). Nothing real is
ever sent.

Each test builds its own restaurant(s) the way a real one is set up
(platform API + admin API), with a member of staff in every role.
"""

import itertools
import json
from datetime import date, timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app import booking_management as bm
from app import config, email_client, inventory, llm, models, orders, roles, support, whatsapp_client
from app.database import SessionLocal
from app.knowledge import build_restaurant_context
from app.main import app
from app.staff_handoff import HANDOFF_TOOL_NAME as HANDOFF
from app.whatsapp_processing import process_incoming_message
from phase1_support import create_password_user, login, unique_email

import test_staff_booking_notifications as t8
import test_whatsapp_booking as wa
from test_booking_management import ScriptedGemini

outbox = t8.outbox
PASSWORD = "e2e platform passphrase"
ROLES = ("owner", "manager", "front_desk", "kitchen_staff", "waiter", "accountant")
_ids = itertools.count(1)
FRONTEND = "/admin.html"


def _future(days=12):
    return date.today() + timedelta(days=days + next(_ids) % 40)


class Site:
    """One restaurant set up through the real APIs, with staff in every role."""

    def __init__(self, client, admin_headers, name, *, ordering=True, booking=True):
        self.client, self.admin = client, admin_headers
        r = client.post("/admin/platform/restaurants", headers=admin_headers, json={
            "name": name, "address": "1 Market St", "phone": "0161 000 0000", "email": "hello@example.com"})
        assert r.status_code in (200, 201), r.text
        self.id = r.json()["restaurant"]["id"]
        self._admin("PATCH", "", {"map_link": "https://maps.example/r", "seating_capacity": 30})
        self._admin("POST", "/opening-hours", {"days": [
            {"day_of_week": d, "open_time": "11:00", "close_time": "23:00", "is_closed": False}
            for d in ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")]})
        self.menu = {}
        for category, item, price in (("Mains", "Pie", 12.0), ("Sides", "Chips", 4.0), ("Mains", "Soup", 6.0)):
            body = self._admin("POST", "/menu", {"category": category, "name": item, "price": price}).json()
            self.menu[item] = body["menu_item"]["id"]
        self.widget_key = self._admin("POST", "/widget-config", {
            "is_active": True, "booking_enabled": booking, "ordering_enabled": ordering}).json()["widget_key"]
        self._admin("POST", "/widget-config/origins", {"origin": f"https://site{self.id}.example"})
        self.emails, self.ids, self._sessions = {}, {}, {}
        db = SessionLocal()
        try:
            for role in ROLES:
                email = unique_email(f"{role}-{self.id}")
                self.ids[role] = create_password_user(db, email, PASSWORD, restaurant_roles=[(self.id, role)])
                self.emails[role] = email
        finally:
            db.close()
        self.token = None

    def _admin(self, method, path, body=None):
        r = self.client.request(method, f"/admin/restaurant/{self.id}{path}", headers=self.admin, json=body)
        assert r.status_code < 300, (path, r.status_code, r.text)
        return r

    def staff(self, role):
        """A signed-in https client for this role (one session each)."""
        if role not in self._sessions:
            c = TestClient(app, base_url="https://testserver", raise_server_exceptions=False)
            c.__enter__()
            r = login(c, self.emails[role], PASSWORD)
            assert r.status_code == 200, r.text
            c.headers["X-CSRF-Token"] = r.json()["csrf_token"]
            self._sessions[role] = c
        return self._sessions[role]

    def url(self, path):
        return f"/admin/restaurant/{self.id}{path}"

    def widget(self, text):
        headers = {"X-Conversation-Token": self.token} if self.token else {}
        r = self.client.post(f"/widget/{self.widget_key}/chat", json={"message": text}, headers=headers)
        self.token = r.headers.get("X-Conversation-Token", self.token)
        return r

    def close(self):
        for c in self._sessions.values():
            c.__exit__(None, None, None)


@pytest.fixture()
def sites(client, admin_headers):
    made = []

    def make(name="E2E Bistro", **kw):
        site = Site(client, admin_headers, f"{name} {next(_ids)}", **kw)
        made.append(site)
        return site

    yield make
    for site in made:
        site.close()


@pytest.fixture()
def wa_out(monkeypatch):
    sent = []
    monkeypatch.setattr(whatsapp_client, "send_text_message", lambda pnid, to, text: sent.append((pnid, to, text)))
    return sent


def _whatsapp(site, whatsapp_number):
    n = next(_ids)
    pnid = whatsapp_number(site.id, phone_number_id=f"10000000177{n:05d}", display_phone_number=f"+1555177{n:04d}")
    sender = f"4479177{n:05d}"

    def send(text):
        process_incoming_message(pnid, wa._text_message(f"wamid.e2e.{next(_ids)}", sender, text))

    return send, "+" + sender


def _db(fn):
    db = SessionLocal()
    try:
        return fn(db)
    finally:
        db.close()


# =============================================================================================
# Workflow A — booking: AI -> availability -> booking -> confirmation -> staff -> change/cancel
# =============================================================================================

def test_workflow_a_booking_lifecycle(sites, monkeypatch, outbox):
    site = sites("Booking House")
    gemini = ScriptedGemini(monkeypatch)
    day = _future()
    email, phone = "bella.booker@example.com", "07700 900321"

    gemini.plan(None, None, "We're open 11:00-23:00; plenty of tables that day.")
    assert site.widget(f"Any tables on {day.isoformat()}?").status_code == 200
    assert "AVAILABILITY SUMMARY" in gemini.configs[0].system_instruction       # real availability given to the AI

    gemini.plan(llm.BOOKING_TOOL_NAME, t8._args(day=day, customer="Bella Booker", email=email, phone=phone),
                "You're booked!")
    assert site.widget("Book 4 people at 1pm, Bella Booker").json()["reply"] == "You're booked!"
    result = gemini.results[-1]
    assert result["status"] == "confirmed"
    booking_id = result["booking_id"]

    staff_mail = {e["to"] for e in outbox.staff()}
    assert staff_mail == {site.emails[r] for r in ("owner", "manager", "front_desk")}   # booking staff only
    assert [e["to"] for e in outbox.customer()] == [email]
    listed = site.staff("front_desk").get(site.url("/bookings")).json()
    assert [b["id"] for b in listed] == [booking_id]

    overview = site.staff("owner").get(site.url(f"/operations/overview?date={day.isoformat()}")).json()
    assert (overview["bookings"]["confirmed"], overview["bookings"]["covers"]) == (1, 4)

    ident = {"booking_reference": f"#{booking_id}", "email": email, "phone": phone}
    gemini.plan(bm.LOOKUP_TOOL, ident, "Found it.")
    site.widget("What's my booking?")
    assert gemini.results[-1]["status"] == "found"
    gemini.plan(bm.CHANGE_TOOL, {**ident, "new_time": "19:30"}, "Reply yes to confirm 19:30.")
    site.widget("Move it to 7:30pm")
    code = gemini.results[-1]["confirmation_code"]
    gemini.plan(bm.CHANGE_TOOL, {**ident, "confirmation_code": code}, "Changed.")
    site.widget("yes")
    assert gemini.results[-1]["status"] == "changed"
    gemini.plan(bm.CANCEL_TOOL, ident, "Cancel? Reply yes.")
    site.widget("Actually cancel it")
    code = gemini.results[-1]["confirmation_code"]
    gemini.plan(bm.CANCEL_TOOL, {**ident, "confirmation_code": code}, "Cancelled.")
    site.widget("yes")

    booking = _db(lambda db: db.get(models.Booking, booking_id))
    assert booking.status == "cancelled" and booking.booking_time.strftime("%H:%M") == "19:30"
    customer_mail = [e["text"] for e in outbox if e["to"] == email]
    assert any("has been cancelled" in t for t in customer_mail) and len(customer_mail) >= 3
    overview = site.staff("manager").get(site.url(f"/operations/overview?date={day.isoformat()}")).json()
    assert (overview["bookings"]["confirmed"], overview["bookings"]["cancelled"]) == (0, 1)


# =============================================================================================
# Workflow B — order: menu -> availability -> order -> staff -> kitchen -> collection
# =============================================================================================

def _order_args(**over):
    args = {"customer_name": "Olly Order", "phone": "07700 900555", "email": "olly@example.com",
            "items": [{"item": "Pie", "quantity": 2}, {"item": "Chips", "quantity": 1}]}
    args.update(over)
    return args


def test_workflow_b_order_lifecycle_with_inventory(sites, monkeypatch, outbox):
    site = sites("Order Kitchen")
    manager, kitchen, owner = site.staff("manager"), site.staff("kitchen_staff"), site.staff("owner")
    flour = manager.post(site.url("/inventory/items"), json={
        "name": "Flour", "category": "Dry", "unit": "kg", "opening_quantity": "5", "min_threshold": "1"}).json()
    manager.put(site.url(f"/inventory/menu/{site.menu['Pie']}/recipe"),
                json={"ingredients": [{"inventory_item_id": flour["id"], "quantity": "250", "unit": "g"}]})
    kitchen.post(site.url(f"/inventory/menu/{site.menu['Soup']}/availability"), json={"availability": "sold_out"})

    gemini = ScriptedGemini(monkeypatch)
    gemini.plan(orders.PLACE_ORDER_TOOL, _order_args(items=[{"item": "Soup", "quantity": 1}]), "Soup is sold out.")
    site.widget("One soup please")
    assert gemini.results[-1]["status"] == "rejected" and "Soup" in gemini.results[-1]["reason"]
    assert "Soup: £6.00 [SOLD OUT" in gemini.configs[-1].system_instruction

    gemini.plan(orders.PLACE_ORDER_TOOL, _order_args(), "Order received!")
    site.widget("2 pies and chips please")
    placed = gemini.results[-1]
    assert placed["status"] == "received"
    order_id = int(placed["order_reference"][1:])

    order_staff = {e["to"] for e in outbox if e["log_label"].startswith("staff_order")}
    assert order_staff == {site.emails[r] for r in ("owner", "manager", "front_desk", "kitchen_staff", "waiter")}
    staff_text = next(e["text"] for e in outbox if e["log_label"].startswith("staff_order"))
    assert "2 x Pie" in staff_text and "07700" not in staff_text and "olly@" not in staff_text
    assert any(e["to"] == "olly@example.com" and "received" in e["subject"] for e in outbox)
    assert _db(lambda db: db.get(models.InventoryItem, flour["id"]).quantity_micro) == 5_000_000   # not yet

    def live():
        return owner.get(site.url("/operations/overview")).json()["live_orders"]

    assert live() == {"awaiting_acceptance": 1, "in_kitchen": 0, "ready_for_collection": 0}
    for to, frm in (("accepted", "new"), ("preparing", "accepted")):
        assert kitchen.post(site.url(f"/orders/{order_id}/status"),
                            json={"to_status": to, "expected_status": frm}).status_code == 200
    assert _db(lambda db: db.get(models.InventoryItem, flour["id"]).quantity_micro) == 4_500_000   # 2 x 250 g
    deduction = kitchen.get(site.url("/inventory/order-deductions")).json()
    assert deduction[0]["unmapped_items"] == ["Chips"]               # no recipe: nothing invented
    assert live() == {"awaiting_acceptance": 0, "in_kitchen": 1, "ready_for_collection": 0}
    site.staff("waiter").post(site.url(f"/orders/{order_id}/status"),
                              json={"to_status": "ready", "expected_status": "preparing"})
    assert any(e["to"] == "olly@example.com" and "ready for collection" in e["text"] for e in outbox)
    assert live() == {"awaiting_acceptance": 0, "in_kitchen": 0, "ready_for_collection": 1}
    site.staff("front_desk").post(site.url(f"/orders/{order_id}/status"),
                                  json={"to_status": "completed", "expected_status": "ready"})
    gemini.plan(orders.ORDER_STATUS_TOOL, {"order_reference": f"#{order_id}", "phone": "07700900555"}, "Done.")
    site.widget("Is my order ready?")
    assert gemini.results[-1]["order_status"] == "Completed"

    # cancellation rule: accepted -> cancelled restores stock
    gemini.plan(orders.PLACE_ORDER_TOOL, _order_args(items=[{"item": "Pie", "quantity": 4}]), "OK")
    site.widget("4 more pies")
    second = int(gemini.results[-1]["order_reference"][1:])
    kitchen.post(site.url(f"/orders/{second}/status"), json={"to_status": "accepted", "expected_status": "new"})
    assert _db(lambda db: db.get(models.InventoryItem, flour["id"]).quantity_micro) == 3_500_000
    kitchen.post(site.url(f"/orders/{second}/status"), json={"to_status": "cancelled", "expected_status": "accepted"})
    assert _db(lambda db: db.get(models.InventoryItem, flour["id"]).quantity_micro) == 4_500_000
    assert any(e["to"] == "olly@example.com" and "cancelled" in e["text"] for e in outbox)
    assert site.staff("accountant").post(site.url(f"/orders/{order_id}/status"),
                                         json={"to_status": "cancelled", "expected_status": "completed"}
                                         ).status_code == 403


# =============================================================================================
# Workflow C — support: question -> AI answer -> handoff -> case -> staff -> reply -> resolution
# =============================================================================================

def test_workflow_c_support_on_whatsapp(sites, monkeypatch, outbox, wa_out, whatsapp_number):
    site = sites("Support Cafe")
    send, phone = _whatsapp(site, whatsapp_number)
    gemini = ScriptedGemini(monkeypatch)
    gemini.plan(None, None, "Yes, there's street parking nearby.")
    send("Is there parking?")
    gemini.plan(HANDOFF, {"reason": "complaint", "summary": "Cold food at last visit", "customer_name": "Wes"},
                "I've passed this to the team.")
    send("My food was cold last week, I want to talk to someone")
    reference = gemini.results[-1]["support_reference"]
    case_id = int(reference.split("-")[1])
    handoff_mail = {e["to"] for e in outbox if e["log_label"].startswith("staff_handoff") or "handoff" in e["log_label"]}
    assert handoff_mail == {site.emails[r] for r in ("owner", "manager", "front_desk")}

    desk = site.staff("front_desk")
    case = desk.get(site.url(f"/support/cases/{case_id}")).json()
    assert (case["channel"], case["customer_phone"], case["priority"], case["whatsapp_window_open"]) == \
           ("whatsapp", phone, "high", True)
    desk_id = site.ids["front_desk"]
    case = desk.post(site.url(f"/support/cases/{case_id}/assign"),
                     json={"admin_user_id": desk_id, "expected_version": case["version"]}).json()
    case = desk.post(site.url(f"/support/cases/{case_id}/messages"),
                     json={"kind": "internal_note", "body": "SECRET-NOTE regular, be generous"}).json()
    case = desk.post(site.url(f"/support/cases/{case_id}/messages"),
                     json={"kind": "staff_reply", "body": "So sorry Wes — your next meal is on us."}).json()
    reply = next(m for m in desk.get(site.url(f"/support/cases/{case_id}")).json()["messages"]
                 if m["kind"] == "staff_reply")
    assert reply["delivery_status"] == "sent" and reply["delivery_channel"] == "whatsapp"
    assert any("next meal is on us" in text for _, _, text in wa_out)

    gemini.plan(support.CHECK_TOOL, {}, "The team replied.")
    send("Any update?")
    lookup = gemini.results[-1]
    assert [r["text"] for r in lookup["staff_replies"]] == ["So sorry Wes — your next meal is on us."]

    case = desk.get(site.url(f"/support/cases/{case_id}")).json()
    desk.post(site.url(f"/support/cases/{case_id}/status"),
              json={"to_status": "resolved", "expected_version": case["version"]})
    assert any("has been marked as resolved" in text for _, _, text in wa_out)
    conv = _db(lambda db: db.query(models.Conversation).filter_by(restaurant_id=site.id, channel="whatsapp").one())
    assert conv.needs_attention is False
    assert site.staff("owner").get(site.url("/operations/overview")).json()["support"]["open"] == 0
    everything_sent = json.dumps(wa_out) + json.dumps(list(outbox)) + json.dumps(lookup)
    assert "SECRET-NOTE" not in everything_sent                      # internal notes never leave the inbox
    assert site.staff("kitchen_staff").get(site.url(f"/support/cases/{case_id}")).status_code == 403


# =============================================================================================
# Workflow D — inventory: receive -> recipe -> order -> deduction -> alert -> availability
# =============================================================================================

def test_workflow_d_inventory_drives_alerts_and_availability(sites, monkeypatch, outbox, db):
    site = sites("Stock Room")
    manager, kitchen = site.staff("manager"), site.staff("kitchen_staff")
    eggs = manager.post(site.url("/inventory/items"), json={
        "name": "Eggs", "category": "Dairy", "unit": "piece", "min_threshold": "4"}).json()
    r = kitchen.post(site.url(f"/inventory/items/{eggs['id']}/movements"),
                     json={"movement_type": "received", "quantity": "10", "purchase_reference": "DEL-881"})
    assert r.status_code == 201 and r.json()["balance_after"] == "10"
    assert kitchen.put(site.url(f"/inventory/menu/{site.menu['Pie']}/recipe"),
                       json={"ingredients": []}).status_code == 403                 # recipes: managers only
    manager.put(site.url(f"/inventory/menu/{site.menu['Pie']}/recipe"),
                json={"ingredients": [{"inventory_item_id": eggs["id"], "quantity": "3"}]})

    def place_and_accept(item, qty):
        conv = models.Conversation(restaurant_id=site.id, public_token=f"tok-{next(_ids)}-padding-x", channel="web")
        db.add(conv)
        db.commit()
        handler = orders.make_order_tool_handler(db, db.get(models.Restaurant, site.id), conv, "web", [], [])
        result = handler(orders.PLACE_ORDER_TOOL, _order_args(items=[{"item": item, "quantity": qty}]))
        if result["status"] != "received":
            return result
        oid = int(result["order_reference"][1:])
        assert kitchen.post(site.url(f"/orders/{oid}/status"),
                            json={"to_status": "accepted", "expected_status": "new"}).status_code == 200
        return result

    alerts = lambda: [e for e in outbox if e["log_label"].startswith("inventory_alert")]   # noqa: E731
    place_and_accept("Pie", 2)                                          # 10 -> 4: low
    assert {e["to"] for e in alerts()} == {site.emails["owner"], site.emails["manager"]}
    place_and_accept("Chips", 3)                                         # no recipe: no deduction
    assert _db(lambda d: d.get(models.InventoryItem, eggs["id"]).quantity_micro) == 4_000_000
    assert _db(lambda d: d.query(models.StockMovement).filter_by(restaurant_id=site.id,
                                                                  movement_type="usage").count()) == 1
    place_and_accept("Pie", 1)                                           # 4 -> 1: still low, no new email
    assert len(alerts()) == 2
    db.expire_all()
    menu = {m["name"]: m for m in kitchen.get(site.url("/inventory/menu")).json()}
    assert (menu["Pie"]["effective"], menu["Pie"]["portions_in_stock"]) == ("uncertain", 0)
    assert "Pie: £12.00 [MAY BE UNAVAILABLE" in build_restaurant_context(db, site.id)
    assert place_and_accept("Pie", 1)["status"] == "rejected"            # can't be ordered now
    kitchen.post(site.url(f"/inventory/items/{eggs['id']}/movements"),
                 json={"movement_type": "received", "quantity": "24"})
    db.expire_all()
    assert "MAY BE UNAVAILABLE" not in build_restaurant_context(db, site.id)
    kitchen.post(site.url(f"/inventory/menu/{site.menu['Chips']}/availability"), json={"availability": "sold_out"})
    db.expire_all()
    assert "Chips: £4.00 [SOLD OUT" in build_restaurant_context(db, site.id)
    stock = site.staff("owner").get(site.url("/operations/overview")).json()["inventory"]
    assert stock["low"] == [] and stock["out"] == [] and {"name": "Chips", "status": "sold_out"} in \
        stock["menu_not_available"]


def test_inactive_ingredients_are_not_deducted(sites, db):
    """Task 17 consistency fix: an inactive (untracked) item is skipped by order
    deduction, as it already was by availability, alerts and stock lists."""
    site = sites("Inactive Stock")
    manager = site.staff("manager")
    salt = manager.post(site.url("/inventory/items"), json={
        "name": "Salt", "category": "Dry", "unit": "g", "opening_quantity": "100"}).json()
    manager.put(site.url(f"/inventory/menu/{site.menu['Pie']}/recipe"),
                json={"ingredients": [{"inventory_item_id": salt["id"], "quantity": "5"}]})
    manager.patch(site.url(f"/inventory/items/{salt['id']}"), json={"expected_version": salt["version"],
                                                                    "is_active": False})
    conv = models.Conversation(restaurant_id=site.id, public_token=f"tok-{next(_ids)}-padding-x", channel="web")
    db.add(conv)
    db.commit()
    handler = orders.make_order_tool_handler(db, db.get(models.Restaurant, site.id), conv, "web", [], [])
    oid = int(handler(orders.PLACE_ORDER_TOOL, _order_args(items=[{"item": "Pie", "quantity": 2}]))
              ["order_reference"][1:])
    site.staff("kitchen_staff").post(site.url(f"/orders/{oid}/status"),
                                     json={"to_status": "accepted", "expected_status": "new"})
    assert _db(lambda d: d.get(models.InventoryItem, salt["id"]).quantity_micro) == 100_000_000
    assert _db(lambda d: d.query(models.StockMovement).filter_by(inventory_item_id=salt["id"],
                                                                  movement_type="usage").count()) == 0


# =============================================================================================
# Workflow E — management: overview -> figures -> AI manager assistant (read-only)
# =============================================================================================

class ToolScript:
    def __init__(self, monkeypatch, steps):
        self.steps, self.results, self.configs = list(steps), [], []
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


def test_workflow_e_overview_and_read_only_manager_assistant(sites, monkeypatch, outbox, db):
    site = sites("Manager Grill")
    conv = models.Conversation(restaurant_id=site.id, public_token=f"tok-{next(_ids)}-padding-x", channel="web")
    db.add(conv)
    db.commit()
    handler = orders.make_order_tool_handler(db, db.get(models.Restaurant, site.id), conv, "web", [], [])
    oid = int(handler(orders.PLACE_ORDER_TOOL, _order_args())["order_reference"][1:])
    booking = models.Booking(restaurant_id=site.id, customer_name="B", phone="1", email="b@example.com",
                             booking_date=date.today(), booking_time=__import__("datetime").time(20, 0),
                             party_size=6)
    db.add(booking)
    db.commit()

    owner = site.staff("owner")
    o = owner.get(site.url("/operations/overview")).json()
    assert o["orders"]["placed"] == 1 and o["live_orders"]["awaiting_acceptance"] == 1
    assert (o["bookings"]["confirmed"], o["bookings"]["covers"]) == (1, 6)
    assert o["orders"]["placed"] == _db(lambda d: d.query(models.Order).filter_by(restaurant_id=site.id).count())

    script = ToolScript(monkeypatch, [
        ("call", "daily_operations_summary", {}), ("call", "attention_items", {}),
        ("call", "change_order_status", {"order_id": oid, "to_status": "cancelled"}),
        ("call", "record_stock_movement", {"item": "Flour", "quantity": "-10"}),
        ("text", "Confirmed facts: 1 order awaiting acceptance. Recommendations: accept order #%d." % oid)])
    r = owner.post(site.url("/operations/assistant"), json={"question": "Cancel the order and fix stock"})
    assert r.status_code == 200 and "Recommendations" in r.json()["reply"]
    by_name = dict(script.results)
    assert by_name["change_order_status"]["status"] == "rejected"
    assert by_name["record_stock_movement"]["status"] == "rejected"
    assert by_name["daily_operations_summary"]["live_order_queue_now"]["awaiting_acceptance"] == 1
    db.expire_all()
    assert db.get(models.Order, oid).status == "new"                     # nothing changed
    for role in ("front_desk", "kitchen_staff", "waiter", "accountant"):
        assert site.staff(role).get(site.url("/operations/overview")).status_code == 403


# =============================================================================================
# Workflow F — onboarding: super admin -> restaurant -> config -> staff -> widget -> ready
# =============================================================================================

def test_workflow_f_onboarding_to_ready_with_isolation(client, admin_headers, scoped_admin_key, db):
    r = client.post("/admin/platform/restaurants", headers=admin_headers, json={
        "name": f"Fresh Start {next(_ids)}", "address": "2 New Rd", "phone": "0200", "email": "fs@example.com"})
    rid = r.json()["restaurant"]["id"]
    status = lambda: client.get(f"/admin/platform/restaurants/{rid}/onboarding-status",   # noqa: E731
                                headers=admin_headers).json()
    assert status()["overall_status"] == "critical_setup_missing"         # no map link yet
    client.patch(f"/admin/restaurant/{rid}", headers=admin_headers, json={"map_link": "https://maps.example/fs"})
    assert status()["overall_status"] == "incomplete"
    client.post(f"/admin/restaurant/{rid}/menu", headers=admin_headers, json={"category": "Mains", "name": "Dish",
                                                                                 "price": 9})
    client.post(f"/admin/restaurant/{rid}/opening-hours", headers=admin_headers, json={"days": [
        {"day_of_week": d, "open_time": "12:00", "close_time": "22:00", "is_closed": False}
        for d in ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")]})
    key = client.post(f"/admin/restaurant/{rid}/widget-config", headers=admin_headers,
                      json={"is_active": False}).json()["widget_key"]
    assert {c["key"]: c["status"] for c in status()["checks"]}["widget"] == "needs_setup"
    assert client.post(f"/widget/{key}/chat", json={"message": "hi"}).status_code in (403, 404)   # inactive
    client.post(f"/admin/restaurant/{rid}/widget-config", headers=admin_headers, json={"is_active": True})
    client.post(f"/admin/restaurant/{rid}/widget-config/origins", headers=admin_headers,
                json={"origin": "https://fresh.example"})
    assert status()["overall_status"] == "ready"
    listing = {s["restaurant_id"]: s for s in client.get("/admin/platform/restaurants/onboarding-status",
                                                         headers=admin_headers).json()}
    assert listing[rid] == status()

    _, scoped = scoped_admin_key([rid])
    assert client.get(f"/admin/restaurant/{rid}", headers=scoped).status_code == 200
    assert client.get("/admin/restaurant/1", headers=scoped).status_code == 404
    assert client.get("/admin/platform/restaurants/onboarding-status", headers=scoped).status_code == 403
    owner_email = unique_email("fresh-owner")
    create_password_user(db, owner_email, PASSWORD, restaurant_roles=[(rid, "owner")])
    with TestClient(app, base_url="https://testserver") as c:
        r = login(c, owner_email, PASSWORD)
        me = c.get("/admin/me").json()
        assert [a["restaurant_id"] for a in me["restaurant_access"]] == [rid]
        assert c.get("/admin/restaurant/1/bookings").status_code == 404


# =============================================================================================
# Multi-tenant isolation and role permissions (API == dashboard)
# =============================================================================================

ROLE_CHECKS = [  # (permission, method, path, body)
    ("restaurant.view", "GET", "", None), ("bookings.view", "GET", "/bookings", None),
    ("orders.view", "GET", "/orders", None), ("support.view", "GET", "/support/cases", None),
    ("inventory.view", "GET", "/inventory/items", None), ("conversations.view", "GET", "/conversations", None),
    ("operations.view", "GET", "/operations/overview", None), ("billing.view", "GET", "/subscription", None),
    ("restaurant.manage", "POST", "/faqs", {"question": "Q?", "answer": "A."}),
    ("bookings.manage", "POST", "/bookings", "BOOKING"),
    ("inventory.manage", "POST", "/inventory/items", {"name": "X", "category": "Y", "unit": "g"}),
]


def _body(spec):
    if spec == "BOOKING":
        return {"customer_name": "Matrix", "phone": "0700", "email": "m@example.com",
                "booking_date": _future(60).isoformat(), "booking_time": "18:00", "party_size": 2}
    return spec


@pytest.mark.parametrize("role", ROLES)
def test_every_role_gets_exactly_its_permissions_and_nothing_elsewhere(sites, role):
    mine, theirs = sites("Tenant A"), sites("Tenant B")
    c = mine.staff(role)
    me = c.get("/admin/me").json()
    [grant] = me["restaurant_access"]
    assert set(grant["permissions"]) == roles.ROLE_PERMISSIONS[role]         # what the dashboard is told
    for permission, method, path, body in ROLE_CHECKS:
        allowed = permission in roles.ROLE_PERMISSIONS[role]
        r = c.request(method, mine.url(path), json=_body(body))
        assert (r.status_code < 300) == allowed, (role, permission, r.status_code, r.text[:120])
        other = c.request(method, theirs.url(path), json=_body(body))
        assert other.status_code == 404, (role, path, other.status_code)   # another restaurant: not found


def test_platform_support_reads_everything_and_changes_nothing(sites, db):
    site = sites("Support Watch")
    email = unique_email("platform-support")
    create_password_user(db, email, PASSWORD, platform_role="support_admin")
    with TestClient(app, base_url="https://testserver") as c:
        c.headers["X-CSRF-Token"] = login(c, email, PASSWORD).json()["csrf_token"]
        me = c.get("/admin/me").json()
        assert set(me["platform_permissions"]) == roles.READ_ONLY_PERMISSIONS
        for permission, method, path, body in ROLE_CHECKS:
            r = c.request(method, site.url(path), json=_body(body))
            assert (r.status_code < 300) == (method == "GET"), (permission, r.status_code)


def test_the_dashboard_has_no_private_copy_of_the_role_rules():
    html = open(__import__("pathlib").Path(__file__).resolve().parents[2] / "frontend" / "admin.html",
                encoding="utf-8").read()
    for stale in ("HANDOFF_MANAGER_ROLES", "ORDER_MANAGER_ROLES", "SUPPORT_MANAGER_ROLES"):
        assert stale not in html
    for gate in ('hasPermission(restaurantId, "conversations.manage")', 'hasPermission(restaurantId, "orders.manage")',
                 'hasPermission(restaurantId, "support.manage")'):
        assert gate in html
    for permission in ("restaurant.manage", "bookings.manage", "billing.manage"):
        assert f'"{permission}"' in html and permission in roles.ALL_PERMISSIONS


def test_sessions_unauthenticated_expired_and_logged_out(sites, client):
    site = sites("Session Diner")
    paths = ("/bookings", "/orders", "/support/cases", "/inventory/items", "/operations/overview")
    for path in paths:
        assert client.get(site.url(path)).status_code == 401
    owner = site.staff("owner")
    assert all(owner.get(site.url(p)).status_code == 200 for p in paths)
    db = SessionLocal()
    for row in db.query(models.AdminSession).filter_by(admin_user_id=site.ids["owner"]).all():
        row.revoked_at = __import__("datetime").datetime.utcnow()
    db.commit()
    db.close()
    assert all(owner.get(site.url(p)).status_code == 401 for p in paths)
    manager = site.staff("manager")
    assert manager.post("/auth/logout").status_code in (200, 204)
    assert manager.get(site.url("/bookings")).status_code == 401


# =============================================================================================
# Failure and recovery
# =============================================================================================

def test_gemini_down_never_claims_success(sites, monkeypatch, outbox, wa_out, whatsapp_number):
    site = sites("Outage Inn")

    def down(**kwargs):
        raise RuntimeError("Gemini unavailable")

    monkeypatch.setattr(llm.client.models, "generate_content", down)
    r = site.widget("Book a table")
    assert r.status_code == 500 and "something went wrong" in r.json()["detail"]
    send, _ = _whatsapp(site, whatsapp_number)
    send("hello?")
    assert len(wa_out) == 1 and "couldn't reply just now" in wa_out[0][2]
    assert outbox == [] and _db(lambda d: d.query(models.Booking).filter_by(restaurant_id=site.id).count()) == 0


def test_saved_order_is_reported_and_notified_when_the_reply_fails(sites, monkeypatch, outbox):
    site = sites("Half Outage")
    calls = {"n": 0}

    def flaky(model, contents, config):
        calls["n"] += 1
        if calls["n"] == 1:
            return SimpleNamespace(text=None, function_calls=[SimpleNamespace(name=orders.PLACE_ORDER_TOOL,
                                                                                args=_order_args())],
                                   candidates=[SimpleNamespace(content=SimpleNamespace(role="model", parts=[]))])
        raise RuntimeError("Gemini died mid-turn")

    monkeypatch.setattr(llm.client.models, "generate_content", flaky)
    r = site.widget("2 pies and chips")
    [order] = _db(lambda d: d.query(models.Order).filter_by(restaurant_id=site.id).all())
    assert r.status_code == 200 and f"Your order #{order.id} has been received" in r.json()["reply"]
    assert {e["to"] for e in outbox if e["log_label"].startswith("staff_order")}
    assert any(e["to"] == "olly@example.com" for e in outbox)


def test_whatsapp_down_and_email_down_are_reported_truthfully(sites, monkeypatch, outbox, whatsapp_number, db):
    site = sites("Delivery Fail")
    send, _ = _whatsapp(site, whatsapp_number)
    monkeypatch.setattr(whatsapp_client, "send_text_message", lambda *a: None)
    gemini = ScriptedGemini(monkeypatch)
    gemini.plan(HANDOFF, {"reason": "complaint", "summary": "Wrong bill"}, "Passed on.")
    send("My bill was wrong")
    case_id = db.query(models.SupportCase.id).filter_by(restaurant_id=site.id).scalar()

    def wa_down(*a):
        raise whatsapp_client.WhatsAppSendError("Meta unavailable")

    monkeypatch.setattr(whatsapp_client, "send_text_message", wa_down)
    monkeypatch.setattr(t8.sbn, "_sleep", lambda s: None)
    desk = site.staff("front_desk")
    desk.post(site.url(f"/support/cases/{case_id}/messages"), json={"kind": "staff_reply", "body": "Refunding"})
    [msg] = [m for m in desk.get(site.url(f"/support/cases/{case_id}")).json()["messages"] if m["kind"] == "staff_reply"]
    assert msg["delivery_status"] == "failed" and msg["delivered_at"] is None

    def email_down(**kw):
        raise email_client.EmailTransientError("Resend unavailable", "http_503")

    monkeypatch.setattr(email_client, "send_email", email_down)
    gemini.plan(llm.BOOKING_TOOL_NAME, t8._args(customer="Email Down"), "Booked!")
    r = site.widget("Book please")
    assert r.json()["reply"] == "Booked!" and gemini.results[-1]["status"] == "confirmed"
    booking = db.query(models.Booking).filter_by(restaurant_id=site.id, customer_name="Email Down").one()
    db.refresh(booking)
    assert booking.confirmation_sent_at is None                          # not marked as sent
    assert db.query(models.AuditEvent).filter_by(action=t8.sbn.NOTIFIED_ACTION,
                                                 restaurant_id=site.id).count() == 0


def test_a_failed_database_write_leaves_no_half_done_order(sites, monkeypatch, db):
    site = sites("Atomic Kitchen")
    conv = models.Conversation(restaurant_id=site.id, public_token=f"tok-{next(_ids)}-padding-x", channel="web")
    db.add(conv)
    db.commit()
    handler = orders.make_order_tool_handler(db, db.get(models.Restaurant, site.id), conv, "web", [], [])
    oid = int(handler(orders.PLACE_ORDER_TOOL, _order_args())["order_reference"][1:])

    def broken(*a, **k):
        raise RuntimeError("database write failed")

    monkeypatch.setattr(inventory, "on_order_status_change", broken)
    r = site.staff("kitchen_staff").post(site.url(f"/orders/{oid}/status"),
                                         json={"to_status": "accepted", "expected_status": "new"})
    assert r.status_code == 500
    db.expire_all()
    assert db.get(models.Order, oid).status == "new"
    assert db.query(models.OrderStatusEvent).filter_by(order_id=oid, to_status="accepted").count() == 0


def test_duplicates_and_concurrent_staff_actions(sites, monkeypatch, outbox, wa_out, whatsapp_number, db):
    site = sites("Busy Night")
    manager = site.staff("manager")
    flour = manager.post(site.url("/inventory/items"), json={
        "name": "Flour", "category": "Dry", "unit": "kg", "opening_quantity": "5"}).json()
    manager.put(site.url(f"/inventory/menu/{site.menu['Pie']}/recipe"),
                json={"ingredients": [{"inventory_item_id": flour["id"], "quantity": "1"}]})
    gemini = ScriptedGemini(monkeypatch)
    gemini.plan(orders.PLACE_ORDER_TOOL, _order_args(items=[{"item": "Pie", "quantity": 1}]), "Received")
    site.widget("A pie")
    gemini.plan(orders.PLACE_ORDER_TOOL, _order_args(items=[{"item": "Pie", "quantity": 1}]), "Already have it")
    site.widget("A pie (again, did it go through?)")
    assert gemini.results[-1]["status"] == "duplicate"
    [order] = db.query(models.Order).filter_by(restaurant_id=site.id).all()
    assert len([e for e in outbox if e["log_label"].startswith("staff_order")]) == 5     # once, to 5 staff
    orders.send_staff_order_notification_task(order.id)                                 # a retried task
    assert len([e for e in outbox if e["log_label"].startswith("staff_order")]) == 5

    first, second = site.staff("kitchen_staff"), site.staff("waiter")
    a = first.post(site.url(f"/orders/{order.id}/status"), json={"to_status": "accepted", "expected_status": "new"})
    b = second.post(site.url(f"/orders/{order.id}/status"), json={"to_status": "accepted", "expected_status": "new"})
    assert sorted((a.status_code, b.status_code)) == [200, 409]
    assert _db(lambda d: d.get(models.InventoryItem, flour["id"]).quantity_micro) == 4_000_000   # once

    send, _ = _whatsapp(site, whatsapp_number)
    gemini.plan(None, None, "Hello!")
    message = wa._text_message("wamid.e2e.duplicate", "447900111222", "hi")
    pnid = db.query(models.WhatsAppNumber.phone_number_id).filter_by(restaurant_id=site.id).scalar()
    process_incoming_message(pnid, message)
    process_incoming_message(pnid, message)                              # Meta retries the same webhook
    assert len(wa_out) == 1


def test_whatsapp_order_updates_respect_the_24_hour_window(sites, monkeypatch, outbox, wa_out, whatsapp_number, db):
    site = sites("Window Bistro")
    send, phone = _whatsapp(site, whatsapp_number)
    gemini = ScriptedGemini(monkeypatch)
    gemini.plan(orders.PLACE_ORDER_TOOL, _order_args(email=None), "Received")
    send("A pie please")
    order_id = int(gemini.results[-1]["order_reference"][1:])
    kitchen = site.staff("kitchen_staff")
    kitchen.post(site.url(f"/orders/{order_id}/status"), json={"to_status": "accepted", "expected_status": "new"})
    assert any("has been accepted" in t for _, _, t in wa_out)
    conv = db.query(models.Conversation).filter_by(restaurant_id=site.id, channel="whatsapp").one()
    for m in db.query(models.Message).filter_by(conversation_id=conv.id, role="user").all():
        m.created_at = m.created_at - timedelta(hours=25)               # customer last wrote 25 h ago
    db.commit()
    before = len(wa_out)
    kitchen.post(site.url(f"/orders/{order_id}/status"), json={"to_status": "preparing", "expected_status": "accepted"})
    kitchen.post(site.url(f"/orders/{order_id}/status"), json={"to_status": "ready", "expected_status": "preparing"})
    assert len(wa_out) == before                                        # outside the window: not sent
    event = db.query(models.OrderStatusEvent).filter_by(order_id=order_id, to_status="ready").one()
    db.refresh(event)
    assert event.customer_notified_at is None                           # and never recorded as sent


def test_invalid_or_missing_configuration(sites, monkeypatch, outbox, wa_out, db):
    site = sites("Config Gaps", ordering=False, booking=False)
    gemini = ScriptedGemini(monkeypatch)
    gemini.plan(None, None, "Hi")
    site.widget("hello")
    declared = gemini.declared()
    assert orders.PLACE_ORDER_TOOL not in declared and llm.BOOKING_TOOL_NAME not in declared
    process_incoming_message("999999999999999", wa._text_message("wamid.e2e.unmapped", "447900000001", "hi"))
    assert wa_out == []                                                  # unknown number: dropped, no reply
    monkeypatch.setattr(config, "RESEND_API_KEY", "")
    conv = models.Conversation(restaurant_id=site.id, public_token=f"tok-{next(_ids)}-padding-x", channel="web")
    db.add(conv)
    db.commit()
    site._admin("POST", "/widget-config", {"ordering_enabled": True})
    handler = orders.make_order_tool_handler(db, db.get(models.Restaurant, site.id), conv, "web", [], [])
    result = handler(orders.PLACE_ORDER_TOOL, _order_args())
    assert "email" not in result.get("what_to_tell_the_customer", "").lower()   # never promises an email
    orders.send_staff_order_notification_task(int(result["order_reference"][1:]))
    assert outbox == []


def test_setting_up_an_empty_item_sends_no_alert(sites, outbox):
    """Task 17: creating an item is not a stock event, so no "OUT OF STOCK" email;
    the first real drop after a restock still alerts."""
    site = sites("Quiet Setup")
    manager = site.staff("manager")
    item = manager.post(site.url("/inventory/items"), json={
        "name": "Cream", "category": "Dairy", "unit": "litre", "min_threshold": "2"}).json()
    assert item["level"] == "out" and outbox == []
    kitchen = site.staff("kitchen_staff")
    kitchen.post(site.url(f"/inventory/items/{item['id']}/movements"), json={"movement_type": "received", "quantity": "5"})
    kitchen.post(site.url(f"/inventory/items/{item['id']}/movements"),
                 json={"movement_type": "wastage", "quantity": "4", "reason": "Spilt"})
    assert [e["subject"] for e in outbox if e["log_label"].startswith("inventory_alert")] == \
           [f"Stock alert: Cream running low — {db_name(site)}"] * 2


def db_name(site):
    return _db(lambda d: d.get(models.Restaurant, site.id).name)


@pytest.mark.parametrize("role", ["owner", "kitchen_staff", "accountant"])
def test_login_response_lists_each_grants_real_permissions(sites, role):
    """Every response that carries a grant (login, /admin/me) derives its
    permissions from app/roles.py -- never an empty or stale list."""
    site = sites("Login Grants")
    with TestClient(app, base_url="https://testserver") as c:
        body = login(c, site.emails[role], PASSWORD).json()
        [grant] = body["restaurant_access"]
        assert set(grant["permissions"]) == roles.ROLE_PERMISSIONS[role] and grant["permissions"]
