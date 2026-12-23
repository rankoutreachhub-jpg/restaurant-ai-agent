"""
Receptionist Task 12 — kitchen order management.

Customers order (collection) through the AI on the widget, /chat and
WhatsApp when the restaurant has switched online ordering on; staff move
orders New -> Accepted -> Preparing -> Ready -> Completed (or Cancelled)
through the authenticated order API. Gemini, the WhatsApp Send API and the
final email send are fakes: no real message or email is ever sent.
"""

import itertools
import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError

from app import config, email_client, llm, models, orders, whatsapp_client
from app.main import app
from app.whatsapp_processing import process_incoming_message
from phase1_support import create_password_user, login, unique_email

import test_staff_booking_notifications as t8
import test_whatsapp_booking as wa

outbox = t8.outbox                      # re-exported fixture (email recorder, email configured)
PASSWORD = "kitchen orders passphrase"
_ids = itertools.count(1)
ALL_ROLES = ("owner", "manager", "front_desk", "kitchen_staff", "waiter", "accountant")
MANAGERS = ("owner", "manager", "front_desk", "kitchen_staff", "waiter")


# --- Helpers ---------------------------------------------------------------------------

def _menu(db, restaurant_id):
    for category, name, price in (("Mains", "Fish and Chips", 12.5), ("Mains", "Veggie Burger", 10.0),
                                  ("Sides", "Chips", 3.5), ("Drinks", "Lemonade", 2.75),
                                  ("Starters", "Soup", 5.0), ("Mains", "Soup", 9.0)):
        db.add(models.MenuItem(restaurant_id=restaurant_id, category=category, name=name, price=price,
                               description="", dietary_tags=""))
    db.commit()


def _settings(client, admin_headers, restaurant_id, ordering=True, booking=True):
    r = client.post(f"/admin/restaurant/{restaurant_id}/widget-config", headers=admin_headers,
                    json={"is_active": True, "ordering_enabled": ordering, "booking_enabled": booking})
    assert r.status_code == 201, r.text
    return r.json()["widget_key"]


def _order_args(**overrides):
    args = {"customer_name": "Olive Order", "phone": "07700 900888",
            "items": [{"item": "Fish and Chips", "quantity": 2, "instructions": "No vinegar"},
                      {"item": "lemonade", "quantity": 1}],
            "notes": "Collecting at 7"}
    args.update(overrides)
    return args


def _conversation(db, restaurant_id, channel="web", external_id=None):
    conv = models.Conversation(restaurant_id=restaurant_id, public_token=f"tok-{next(_ids)}-x" * 2,
                               channel=channel, external_id=external_id)
    db.add(conv)
    db.commit()
    return conv


def _handler(db, restaurant_id, conv, channel="web", created=None):
    restaurant = db.get(models.Restaurant, restaurant_id)
    return orders.make_order_tool_handler(db, restaurant, conv, channel, [], created if created is not None else [])


def _place(db, restaurant_id, channel="web", **overrides):
    conv = _conversation(db, restaurant_id, channel)
    result = _handler(db, restaurant_id, conv, channel)(orders.PLACE_ORDER_TOOL, _order_args(**overrides))
    assert result["status"] == "received", result
    return db.get(models.Order, int(result["order_reference"][1:]))


class Gemini:
    def __init__(self, monkeypatch, tool=None, args=None, reply="Thanks!", fail_second=False):
        self.configs, self.results = [], []
        self.tool, self.args, self.reply, self.fail_second = tool, args, reply, fail_second
        monkeypatch.setattr(llm.client.models, "generate_content", self)

    def __call__(self, model, contents, config):
        self.configs.append(config)
        if len(self.configs) == 1 and self.tool:
            return SimpleNamespace(text=None, function_calls=[SimpleNamespace(name=self.tool, args=self.args)],
                                   candidates=[SimpleNamespace(content=SimpleNamespace(role="model", parts=[]))])
        if self.fail_second:
            raise RuntimeError("simulated Gemini failure")
        part = contents[-1].parts[0]
        if getattr(part, "function_response", None) is not None:
            self.results.append(dict(part.function_response.response))
        return SimpleNamespace(text=self.reply, function_calls=[],
                               candidates=[SimpleNamespace(content=SimpleNamespace(role="model", parts=[]))])

    def declared(self):
        return {d.name for t in (self.configs[0].tools or []) for d in t.function_declarations}


def _status(client, headers, restaurant_id, order_id, to, expected):
    return client.post(f"/admin/restaurant/{restaurant_id}/orders/{order_id}/status", headers=headers,
                       json={"to_status": to, "expected_status": expected})


@pytest.fixture()
def staff_session():
    opened = []

    def make(restaurant_id, role=None, platform_role=None):
        email = unique_email(role or platform_role)
        from app.database import SessionLocal
        db = SessionLocal()
        create_password_user(db, email, PASSWORD, platform_role=platform_role,
                             restaurant_roles=[(restaurant_id, role)] if role else [])
        db.close()
        c = TestClient(app, base_url="https://testserver")
        c.__enter__()
        r = login(c, email, PASSWORD)
        assert r.status_code == 200, r.text
        c.headers["X-CSRF-Token"] = r.json()["csrf_token"]
        opened.append(c)
        return c

    yield make
    for c in opened:
        c.__exit__(None, None, None)


# --- The ordering switch ----------------------------------------------------------------

def test_online_ordering_is_off_by_default(client, monkeypatch, admin_headers, db, second_restaurant):
    _menu(db, second_restaurant)
    assert orders.ordering_enabled(db, second_restaurant) is False
    key = t8._widget_key(client, admin_headers, second_restaurant)
    gemini = Gemini(monkeypatch, orders.PLACE_ORDER_TOOL, _order_args(), reply="We don't take orders online.")
    client.post(f"/widget/{key}/chat", json={"message": "2 fish and chips please"})
    assert not ({orders.PLACE_ORDER_TOOL, orders.ORDER_STATUS_TOOL} & gemini.declared())
    assert "Food orders" not in gemini.configs[0].system_instruction
    assert gemini.results == [{"status": "rejected", "reason": "Unknown tool requested."}]
    assert db.query(models.Order).filter_by(restaurant_id=second_restaurant).count() == 0


def test_public_widget_config_does_not_reveal_the_ordering_switch(client, admin_headers, second_restaurant):
    key = _settings(client, admin_headers, second_restaurant, ordering=True)
    assert "ordering_enabled" not in client.get(f"/widget/{key}/config").json()


# --- Placing orders through every channel -------------------------------------------------

@pytest.mark.parametrize("channel", ["widget", "chat", "whatsapp"])
def test_customer_places_an_order_on_every_channel(
    client, monkeypatch, admin_headers, db, second_restaurant, outbox, whatsapp_number, channel
):
    _menu(db, second_restaurant)
    key = _settings(client, admin_headers, second_restaurant)
    gemini = Gemini(monkeypatch, orders.PLACE_ORDER_TOOL, _order_args(), reply="Order #? received.")
    if channel == "widget":
        assert client.post(f"/widget/{key}/chat", json={"message": "order"}).status_code == 200
    elif channel == "chat":
        monkeypatch.setattr(config, "DEMO_CHAT_RESTAURANT_ID", second_restaurant)
        assert client.post("/chat", json={"message": "order"}).status_code == 200
    else:
        replies = wa._stub_send_ok(monkeypatch)
        n = next(_ids)
        pnid = whatsapp_number(second_restaurant, phone_number_id=f"10000000055{n:05d}",
                               display_phone_number=f"+1555055{n:04d}")
        process_incoming_message(pnid, wa._text_message(f"wamid.t12.{n}", f"4479117{n:05d}", "order"))
        assert len(replies) == 1

    assert {orders.PLACE_ORDER_TOOL, orders.ORDER_STATUS_TOOL} <= gemini.declared()
    result = gemini.results[0]
    assert result["status"] == "received" and result["order_status"] == "New"
    assert result["payment"].startswith("Not paid online") and result["estimated_total"] == "£27.75"
    db.expire_all()
    order = db.query(models.Order).filter_by(restaurant_id=second_restaurant).one()
    assert order.channel == ("web" if channel == "chat" else channel) and order.status == "new"
    assert [(i.name, i.quantity, i.unit_price, i.instructions) for i in order.items] == [
        ("Fish and Chips", 2, 12.5, "No vinegar"), ("Lemonade", 1, 2.75, None)]
    assert [(e.from_status, e.to_status, e.actor_type) for e in order.events] == [(None, "new", "customer")]


@pytest.mark.parametrize("change, reason", [
    ({"items": [{"item": "Lobster", "quantity": 1}]}, "Not on the menu: Lobster"),
    ({"items": [{"item": "Soup", "quantity": 1}]}, "say which category"),
    ({"items": [{"item": "Chips", "quantity": 0}]}, "between 1 and 20"),
    ({"items": [{"item": "Chips", "quantity": "lots"}]}, "whole-number quantity"),
    ({"items": []}, "no items"),
    ({"phone": "12"}, "valid phone number"),
    ({"customer_name": " "}, "name is needed"),
    ({"email": "not-an-email"}, "email address isn't valid"),
    ({"items": [{"item": "Chips", "quantity": 20}] * 6}, "at most 100 items"),
])
def test_invalid_orders_are_refused_and_nothing_is_saved(db, second_restaurant, change, reason):
    _menu(db, second_restaurant)
    handle = _handler(db, second_restaurant, _conversation(db, second_restaurant))
    result = handle(orders.PLACE_ORDER_TOOL, _order_args(**change))
    assert result["status"] == "rejected" and reason in result["reason"]
    assert db.query(models.Order).filter_by(restaurant_id=second_restaurant).count() == 0


def test_same_named_items_resolve_with_a_category(db, second_restaurant):
    _menu(db, second_restaurant)
    order = _place(db, second_restaurant, items=[{"item": "Soup", "category": "starters", "quantity": 1}])
    assert [(i.name, i.unit_price) for i in order.items] == [("Soup", 5.0)]


def test_items_from_another_restaurants_menu_are_refused(client, admin_headers, db, second_restaurant):
    other = t8._new_restaurant(client, admin_headers, "Other Kitchen")
    db.add(models.MenuItem(restaurant_id=other, category="Mains", name="Secret Pie", price=9.0))
    db.commit()
    _menu(db, second_restaurant)
    handle = _handler(db, second_restaurant, _conversation(db, second_restaurant))
    result = handle(orders.PLACE_ORDER_TOOL, _order_args(items=[{"item": "Secret Pie", "quantity": 1}]))
    assert result["status"] == "rejected"


# --- Duplicates ---------------------------------------------------------------------------

def test_repeating_the_same_order_in_a_conversation_returns_the_first(db, second_restaurant):
    _menu(db, second_restaurant)
    conv = _conversation(db, second_restaurant)
    created = []
    handle = _handler(db, second_restaurant, conv, created=created)
    first = handle(orders.PLACE_ORDER_TOOL, _order_args())
    again = handle(orders.PLACE_ORDER_TOOL, _order_args(phone="+44 7700 900888",
                                                        items=list(reversed(_order_args()["items"]))))
    assert first["status"] == "received" and again["status"] == "duplicate"
    assert again["order_reference"] == first["order_reference"] and len(created) == 1
    assert db.query(models.Order).filter_by(restaurant_id=second_restaurant).count() == 1


def test_a_simultaneous_duplicate_is_stopped_by_the_database(db, second_restaurant, monkeypatch):
    _menu(db, second_restaurant)
    conv = _conversation(db, second_restaurant)
    first = _handler(db, second_restaurant, conv)(orders.PLACE_ORDER_TOOL, _order_args())
    # Second request races past the "already exists?" check:
    real_query = db.query

    class Blind:
        def __init__(self, q):
            self.q = q

        def filter_by(self, **kw):
            inner = self.q.filter_by(**kw)
            return SimpleNamespace(first=lambda: None, one=inner.one)

    monkeypatch.setattr(db, "query", lambda *m: Blind(real_query(*m)) if m == (models.Order,) else real_query(*m))
    second = _handler(db, second_restaurant, conv)(orders.PLACE_ORDER_TOOL, _order_args())
    monkeypatch.undo()
    assert second["status"] == "duplicate" and second["order_reference"] == first["order_reference"]
    assert db.query(models.Order).filter_by(restaurant_id=second_restaurant).count() == 1


def test_the_unique_constraint_itself_rejects_a_second_row(db, second_restaurant):
    _menu(db, second_restaurant)
    order = _place(db, second_restaurant)
    db.add(models.Order(restaurant_id=second_restaurant, channel="web", status="new", customer_name="x",
                        phone="0700", estimated_total=0, dedupe_key=order.dedupe_key))
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()


def test_a_saved_order_survives_a_failed_reply(client, monkeypatch, admin_headers, db, second_restaurant, outbox):
    _menu(db, second_restaurant)
    key = _settings(client, admin_headers, second_restaurant)
    Gemini(monkeypatch, orders.PLACE_ORDER_TOOL, _order_args(), fail_second=True)
    response = client.post(f"/widget/{key}/chat", json={"message": "order"})
    db.expire_all()
    [order] = db.query(models.Order).filter_by(restaurant_id=second_restaurant).all()
    # Receptionist Task 17: the customer is told the order was received (and no more).
    assert response.status_code == 200
    reply = response.json()["reply"]
    assert f"Your order #{order.id} has been received" in reply and "not paid online" in reply
    assert "accepted" not in reply.lower() and "ready" not in reply.lower()


# --- Order status (customer side) ----------------------------------------------------------

def test_customers_only_see_status_with_the_right_phone_and_restaurant(client, admin_headers, db, second_restaurant):
    _menu(db, second_restaurant)
    order = _place(db, second_restaurant)
    handle = _handler(db, second_restaurant, _conversation(db, second_restaurant))
    found = handle(orders.ORDER_STATUS_TOOL, {"order_reference": f"#{order.id}", "phone": "+447700900888"})
    assert found["status"] == "found" and found["order_status"] == "New"
    assert handle(orders.ORDER_STATUS_TOOL, {"order_reference": f"#{order.id}", "phone": "07700 111111"})["status"] \
        == "not_found"
    other = t8._new_restaurant(client, admin_headers, "Status Neighbour")
    elsewhere = _handler(db, other, _conversation(db, other))
    assert elsewhere(orders.ORDER_STATUS_TOOL, {"order_reference": f"#{order.id}", "phone": "07700 900888"})[
        "status"] == "not_found"


def test_the_ai_only_reports_ready_after_staff_mark_it(client, admin_headers, db, second_restaurant):
    _menu(db, second_restaurant)
    order = _place(db, second_restaurant)
    handle = _handler(db, second_restaurant, _conversation(db, second_restaurant))
    ask = lambda: handle(orders.ORDER_STATUS_TOOL, {"order_reference": f"#{order.id}", "phone": "07700 900888"})  # noqa
    for to, expected in (("accepted", "new"), ("preparing", "accepted")):
        assert _status(client, admin_headers, second_restaurant, order.id, to, expected).status_code == 200
        db.expire_all()
        assert ask()["order_status"] != "Ready"
    _status(client, admin_headers, second_restaurant, order.id, "ready", "preparing")
    db.expire_all()
    assert ask()["order_status"] == "Ready"


# --- Staff status changes --------------------------------------------------------------------

def test_the_full_happy_path_with_history(client, admin_headers, db, second_restaurant):
    _menu(db, second_restaurant)
    order = _place(db, second_restaurant)
    path = [("new", "accepted"), ("accepted", "preparing"), ("preparing", "ready"), ("ready", "completed")]
    for expected, to in path:
        r = _status(client, admin_headers, second_restaurant, order.id, to, expected)
        assert r.status_code == 200, r.text
        assert r.json()["status"] == to and r.json()["allowed_next"] == list(orders.TRANSITIONS[to])
    events = r.json()["events"]
    assert [(e["from_status"], e["to_status"]) for e in events] == [(None, "new")] + path
    assert all(e["created_at"] for e in events)
    audit = db.query(models.AuditEvent).filter_by(action="order.status_changed",
                                                  restaurant_id=second_restaurant).all()
    assert len(audit) == 4 and json.loads(audit[-1].details)["to_status"] == "completed"


@pytest.mark.parametrize("cancel_from", ["new", "accepted", "preparing", "ready"])
def test_cancel_is_allowed_from_every_open_status(client, admin_headers, db, second_restaurant, cancel_from):
    _menu(db, second_restaurant)
    order = _place(db, second_restaurant)
    route = ["new", "accepted", "preparing", "ready"]
    for i in range(route.index(cancel_from)):
        _status(client, admin_headers, second_restaurant, order.id, route[i + 1], route[i])
    r = _status(client, admin_headers, second_restaurant, order.id, "cancelled", cancel_from)
    assert r.status_code == 200 and r.json()["status"] == "cancelled" and r.json()["allowed_next"] == []


@pytest.mark.parametrize("start, to", [
    ("new", "ready"), ("new", "completed"), ("new", "preparing"), ("accepted", "new"),
    ("ready", "preparing"), ("completed", "cancelled"), ("cancelled", "new"), ("completed", "ready"),
])
def test_invalid_transitions_are_refused_and_change_nothing(client, admin_headers, db, second_restaurant, start, to):
    _menu(db, second_restaurant)
    order = _place(db, second_restaurant)
    order.status = start
    db.commit()
    r = _status(client, admin_headers, second_restaurant, order.id, to, start)
    assert r.status_code == 409 and r.json()["current_status"] == start
    db.expire_all()
    assert db.get(models.Order, order.id).status == start


def test_unknown_statuses_are_rejected(client, admin_headers, db, second_restaurant):
    _menu(db, second_restaurant)
    order = _place(db, second_restaurant)
    assert _status(client, admin_headers, second_restaurant, order.id, "paid", "new").status_code == 422
    assert client.get(f"/admin/restaurant/{second_restaurant}/orders?status=paid",
                      headers=admin_headers).status_code == 422


def test_concurrent_updates_only_one_wins(client, admin_headers, db, second_restaurant):
    _menu(db, second_restaurant)
    order = _place(db, second_restaurant)
    first = _status(client, admin_headers, second_restaurant, order.id, "accepted", "new")
    second = _status(client, admin_headers, second_restaurant, order.id, "cancelled", "new")   # stale view
    assert first.status_code == 200
    assert second.status_code == 409 and second.json()["current_status"] == "accepted"
    assert "someone else updated it" in second.json()["detail"]
    db.expire_all()
    assert [e.to_status for e in db.get(models.Order, order.id).events] == ["new", "accepted"]


def test_list_shows_active_orders_by_default_and_recent_finished_on_request(client, admin_headers, db,
                                                                            second_restaurant):
    _menu(db, second_restaurant)
    active = _place(db, second_restaurant)
    done = _place(db, second_restaurant, phone="07700 900889")
    _status(client, admin_headers, second_restaurant, done.id, "cancelled", "new")
    default = client.get(f"/admin/restaurant/{second_restaurant}/orders", headers=admin_headers).json()
    assert [o["id"] for o in default] == [active.id]
    everything = client.get(f"/admin/restaurant/{second_restaurant}/orders?status=new,cancelled",
                            headers=admin_headers).json()
    assert {o["id"] for o in everything} == {active.id, done.id}
    assert everything[0]["items"][0]["name"] == "Fish and Chips" and everything[0]["phone"] == "07700 900888"


# --- Permissions and tenancy --------------------------------------------------------------------

@pytest.mark.parametrize("role", MANAGERS)
def test_order_roles_can_view_and_update(staff_session, db, second_restaurant, role):
    _menu(db, second_restaurant)
    order = _place(db, second_restaurant)
    c = staff_session(second_restaurant, role)
    assert c.get(f"/admin/restaurant/{second_restaurant}/orders").status_code == 200
    assert _status(c, {}, second_restaurant, order.id, "accepted", "new").status_code == 200


def test_accountants_can_neither_view_nor_update(staff_session, db, second_restaurant):
    _menu(db, second_restaurant)
    order = _place(db, second_restaurant)
    c = staff_session(second_restaurant, "accountant")
    assert c.get(f"/admin/restaurant/{second_restaurant}/orders").status_code == 403
    assert _status(c, {}, second_restaurant, order.id, "accepted", "new").status_code == 403
    db.expire_all()
    assert db.get(models.Order, order.id).status == "new"


def test_platform_support_is_read_only(staff_session, db, second_restaurant):
    _menu(db, second_restaurant)
    order = _place(db, second_restaurant)
    c = staff_session(second_restaurant, platform_role="support_admin")
    assert c.get(f"/admin/restaurant/{second_restaurant}/orders").status_code == 200
    assert _status(c, {}, second_restaurant, order.id, "accepted", "new").status_code == 403


def test_unauthenticated_and_csrf_less_requests_are_refused(client, staff_session, db, second_restaurant):
    _menu(db, second_restaurant)
    order = _place(db, second_restaurant)
    assert client.get(f"/admin/restaurant/{second_restaurant}/orders").status_code == 401
    assert _status(client, {}, second_restaurant, order.id, "accepted", "new").status_code == 401
    c = staff_session(second_restaurant, "kitchen_staff")
    del c.headers["X-CSRF-Token"]
    assert _status(c, {}, second_restaurant, order.id, "accepted", "new").status_code == 403


def test_another_restaurants_orders_are_invisible(client, admin_headers, staff_session, db, second_restaurant):
    _menu(db, second_restaurant)
    order = _place(db, second_restaurant)
    other = t8._new_restaurant(client, admin_headers, "Kitchen Neighbour")
    c = staff_session(other, "owner")
    assert c.get(f"/admin/restaurant/{second_restaurant}/orders").status_code == 404
    assert c.get(f"/admin/restaurant/{second_restaurant}/orders/{order.id}").status_code == 404
    assert _status(c, {}, second_restaurant, order.id, "accepted", "new").status_code == 404
    assert c.get(f"/admin/restaurant/{other}/orders/{order.id}").status_code == 404           # forged path
    assert _status(c, {}, other, order.id, "accepted", "new").status_code == 404
    assert c.get(f"/admin/restaurant/{other}/orders").json() == []
    db.expire_all()
    assert db.get(models.Order, order.id).status == "new"


# --- Customer communication --------------------------------------------------------------------

def test_web_customer_with_email_gets_received_and_meaningful_updates_once(
    client, monkeypatch, admin_headers, db, second_restaurant, outbox
):
    _menu(db, second_restaurant)
    key = _settings(client, admin_headers, second_restaurant)
    Gemini(monkeypatch, orders.PLACE_ORDER_TOOL, _order_args(email="olive@example.com"))
    client.post(f"/widget/{key}/chat", json={"message": "order"})
    db.expire_all()
    order = db.query(models.Order).filter_by(restaurant_id=second_restaurant).one()
    for expected, to in (("new", "accepted"), ("accepted", "preparing"), ("preparing", "ready"),
                         ("ready", "completed")):
        _status(client, admin_headers, second_restaurant, order.id, to, expected)
    mails = [e for e in outbox if e["to"] == "olive@example.com"]
    texts = [e["text"] for e in mails]
    assert len(mails) == 3                                         # received, accepted, ready
    assert "has been received" in texts[0] and "not paid online" in texts[0] and "2 x Fish and Chips" in texts[0]
    assert "accepted by the kitchen" in texts[1] and "ready for collection" in texts[2]
    for event in db.get(models.Order, order.id).events:          # rerun: nothing more is sent
        orders.notify_customer_task(event.id)
    assert len([e for e in outbox if e["to"] == "olive@example.com"]) == 3


def test_customer_without_email_on_the_web_gets_no_email(client, monkeypatch, admin_headers, db,
                                                         second_restaurant, outbox):
    _menu(db, second_restaurant)
    key = _settings(client, admin_headers, second_restaurant)
    Gemini(monkeypatch, orders.PLACE_ORDER_TOOL, _order_args())
    client.post(f"/widget/{key}/chat", json={"message": "order"})
    db.expire_all()
    order = db.query(models.Order).filter_by(restaurant_id=second_restaurant).one()
    _status(client, admin_headers, second_restaurant, order.id, "accepted", "new")
    assert outbox == []


def test_whatsapp_customers_get_updates_on_whatsapp(client, monkeypatch, admin_headers, db, second_restaurant,
                                                    outbox, whatsapp_number):
    _menu(db, second_restaurant)
    _settings(client, admin_headers, second_restaurant)
    replies = wa._stub_send_ok(monkeypatch)
    n = next(_ids)
    pnid = whatsapp_number(second_restaurant, phone_number_id=f"10000000054{n:05d}",
                           display_phone_number=f"+1555054{n:04d}")
    Gemini(monkeypatch, orders.PLACE_ORDER_TOOL, _order_args(), reply="Order received.")
    sender = f"4479118{n:05d}"
    process_incoming_message(pnid, wa._text_message(f"wamid.t12w.{n}", sender, "order"))
    db.expire_all()
    order = db.query(models.Order).filter_by(restaurant_id=second_restaurant).one()
    _status(client, admin_headers, second_restaurant, order.id, "accepted", "new")
    _status(client, admin_headers, second_restaurant, order.id, "cancelled", "accepted")
    texts = [(to, text) for _, to, text in replies]
    sender = "+" + sender                                          # WhatsApp numbers are kept in E.164
    assert texts[0] == (sender, "Order received.")                 # the AI's own reply
    assert texts[1][0] == sender and "accepted by the kitchen" in texts[1][1]
    assert texts[2][0] == sender and "has been cancelled by the restaurant" in texts[2][1]
    assert len(texts) == 3 and outbox == []


def test_failed_customer_updates_never_change_the_order(client, monkeypatch, admin_headers, db, second_restaurant,
                                                        outbox, whatsapp_number):
    _menu(db, second_restaurant)
    order = _place(db, second_restaurant, email="fails@example.com")
    monkeypatch.setattr(t8.sbn, "_sleep", lambda s: None)

    def down(**kwargs):
        raise email_client.EmailPermanentError("rejected", "http_422")

    monkeypatch.setattr(email_client, "send_email", down)
    r = _status(client, admin_headers, second_restaurant, order.id, "accepted", "new")
    assert r.status_code == 200 and r.json()["status"] == "accepted"
    db.expire_all()
    accepted = [e for e in db.get(models.Order, order.id).events if e.to_status == "accepted"][0]
    assert accepted.customer_notified_at is None                    # not claimed as sent

    wa_order = _place(db, second_restaurant, channel="whatsapp", phone="07700 900777")
    monkeypatch.setattr(whatsapp_client, "send_text_message",
                        lambda *a, **k: (_ for _ in ()).throw(whatsapp_client.WhatsAppSendError("down")))
    assert _status(client, admin_headers, second_restaurant, wa_order.id, "accepted", "new").status_code == 200


# --- Existing features still work alongside ordering ---------------------------------------------

def test_bookings_still_work_with_ordering_on(client, monkeypatch, admin_headers, db, second_restaurant, outbox):
    owner = t8._staff(second_restaurant, "owner")
    _menu(db, second_restaurant)
    key = _settings(client, admin_headers, second_restaurant)
    gemini = Gemini(monkeypatch, llm.BOOKING_TOOL_NAME, t8._args(customer="Still Books"), reply="Booked!")
    assert client.post(f"/widget/{key}/chat", json={"message": "table"}).json()["reply"] == "Booked!"
    assert {llm.BOOKING_TOOL_NAME, orders.PLACE_ORDER_TOOL, "request_staff_handoff"} <= gemini.declared()
    assert gemini.results[0]["status"] == "confirmed"
    assert [e["to"] for e in outbox.staff()] == [owner]


def test_ordering_without_booking_still_works(client, monkeypatch, admin_headers, db, second_restaurant, outbox):
    _menu(db, second_restaurant)
    key = _settings(client, admin_headers, second_restaurant, ordering=True, booking=False)
    gemini = Gemini(monkeypatch, orders.PLACE_ORDER_TOOL, _order_args())
    client.post(f"/widget/{key}/chat", json={"message": "order"})
    assert llm.BOOKING_TOOL_NAME not in gemini.declared() and orders.PLACE_ORDER_TOOL in gemini.declared()
    assert gemini.results[0]["status"] == "received"


def test_prompts_without_ordering_are_unchanged(monkeypatch):
    gemini = Gemini(monkeypatch)
    llm.generate_reply("hi", [], "DATA", book_tool_handler=lambda a: {})
    assert "Food orders" not in gemini.configs[0].system_instruction
    gemini = Gemini(monkeypatch)
    llm.generate_reply("hi", [], "DATA", order_tool_handler=lambda n, a: {})
    prompt = gemini.configs[0].system_instruction
    assert "Food orders (collection only" in prompt and "never say an order is paid" in prompt
    assert "Never say an order is accepted, being prepared or ready unless" in prompt
