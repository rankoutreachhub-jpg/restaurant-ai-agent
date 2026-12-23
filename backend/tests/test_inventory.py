"""
Receptionist Task 14 — inventory management.

Items, units, stock movements, recipes, order deductions, menu
availability, low-stock alerts, the AI inventory assistant, permissions
and tenancy, through the real API. Gemini and the final email send are
fakes: no real message or email is ever sent.
"""

import itertools
import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app import config, inventory, llm, models, orders
from app.database import SessionLocal
from app.main import app
from phase1_support import create_password_user, login, unique_email

import test_kitchen_orders as t12
import test_staff_booking_notifications as t8

outbox = t8.outbox
PASSWORD = "inventory passphrase"
_ids = itertools.count(1)


# --- Helpers -------------------------------------------------------------------------

def _base(rid):
    return f"/admin/restaurant/{rid}/inventory"


def _item(client, headers, rid, **fields):
    body = {"name": f"Flour {next(_ids)}", "category": "Dry goods", "unit": "kg", "min_threshold": "2", **fields}
    r = client.post(f"{_base(rid)}/items", headers=headers, json=body)
    assert r.status_code == 201, r.text
    return r.json()


def _move(client, headers, rid, item_id, movement_type, quantity, unit=None, reason="test", **extra):
    return client.post(f"{_base(rid)}/items/{item_id}/movements", headers=headers,
                       json={"movement_type": movement_type, "quantity": quantity, "unit": unit, "reason": reason,
                             **extra})


def _get(client, headers, rid, item_id):
    return next(i for i in client.get(f"{_base(rid)}/items?include_inactive=true", headers=headers).json()
                if i["id"] == item_id)


def _recipe(client, headers, rid, menu_item_id, lines):
    return client.put(f"{_base(rid)}/menu/{menu_item_id}/recipe", headers=headers, json={"ingredients": lines})


def _menu_item(db, rid, name="Pie", price=9.0, category="Mains"):
    item = models.MenuItem(restaurant_id=rid, category=category, name=name, price=price)
    db.add(item)
    db.commit()
    return item


def _order(db, rid, lines):
    """lines: [(menu_item, quantity)] -> a NEW order (as placed by a customer)."""
    order = models.Order(restaurant_id=rid, channel="web", status="new", customer_name="Ann", phone="07700900001",
                         estimated_total=0, dedupe_key=f"k{next(_ids)}")
    for menu_item, quantity in lines:
        order.items.append(models.OrderItem(menu_item_id=menu_item.id, name=menu_item.name,
                                            unit_price=menu_item.price, quantity=quantity))
    db.add(order)
    db.commit()
    return order


def _status(client, headers, rid, order_id, to, expected):
    return t12._status(client, headers, rid, order_id, to, expected)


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


# --- Units ------------------------------------------------------------------------------

@pytest.mark.parametrize("quantity, unit, item_unit, micro", [
    ("1.5", "kg", "kg", 1_500_000), ("250", "g", "kg", 250_000), ("1", "g", "kg", 1_000),
    ("0.5", "litre", "ml", 500_000_000), ("330", "ml", "litre", 330_000), (12, "pieces", "piece", 12_000_000),
    ("0.000001", "kg", "kg", 1), (2.25, "kilograms", "g", 2_250_000_000),
])
def test_unit_conversion_is_exact(quantity, unit, item_unit, micro):
    assert inventory.to_micro(quantity, inventory.parse_unit(unit), item_unit) == micro


@pytest.mark.parametrize("quantity, unit, item_unit, message", [
    ("1", "kg", "litre", "can't be converted"), ("1", "ml", "piece", "can't be converted"),
    ("0.0001", "g", "kg", "too precise"), ("-1", "kg", "kg", "negative"), ("0", "kg", "kg", "more than zero"),
    ("abc", "kg", "kg", "number"), ("NaN", "kg", "kg", "number"), ("1e12", "kg", "kg", "too large"),
])
def test_invalid_quantities_and_units_are_refused(quantity, unit, item_unit, message):
    with pytest.raises(inventory.InventoryError, match=message):
        inventory.to_micro(quantity, unit, item_unit)


def test_unknown_unit_and_formatting():
    with pytest.raises(inventory.InventoryError, match="Unit must be"):
        inventory.parse_unit("cups")
    assert [inventory.fmt(v) for v in (2_500_000, 1_000, 0, -750_000, 3_000_000)] == ["2.5", "0.001", "0", "-0.75", "3"]


# --- Items -------------------------------------------------------------------------------

def test_create_item_with_opening_stock_and_details(client, admin_headers, second_restaurant):
    item = _item(client, admin_headers, second_restaurant, name="Plain flour", sku="FL-01", opening_quantity="12.5",
                 max_threshold="25", cost_per_unit="0.85", supplier_name="Mill & Co", supplier_contact="0161 000")
    assert (item["quantity"], item["unit_label"], item["min_threshold"], item["max_threshold"]) == \
           ("12.5", "kg", "2", "25")
    assert (item["cost_per_unit"], item["supplier_name"], item["level"], item["is_active"]) == \
           (0.85, "Mill & Co", None, True)
    [opening] = client.get(f"{_base(second_restaurant)}/movements?item_id={item['id']}", headers=admin_headers).json()
    assert (opening["movement_type"], opening["change"], opening["reason"]) == ("correction", "+12.5",
                                                                              "Opening stock count")


@pytest.mark.parametrize("fields, status, detail", [
    ({"unit": "cups"}, 422, "Unit must be"), ({"min_threshold": "5", "max_threshold": "1"}, 422, "maximum"),
    ({"cost_per_unit": "-1"}, 422, "Cost"), ({"name": "  "}, 422, "required"),
    ({"opening_quantity": "-3"}, 422, "negative"),
])
def test_item_validation(client, admin_headers, second_restaurant, fields, status, detail):
    body = {"name": "X", "category": "Dry", "unit": "kg", **fields}
    r = client.post(f"{_base(second_restaurant)}/items", headers=admin_headers, json=body)
    assert r.status_code == status and detail in r.text


def test_explicit_nulls_and_numbers_are_accepted(client, admin_headers, second_restaurant):
    body = {"name": "Nulls", "category": "Dry", "unit": "kg", "sku": None, "opening_quantity": None,
            "min_threshold": 1.5, "max_threshold": None, "cost_per_unit": None, "supplier_name": None}
    r = client.post(f"{_base(second_restaurant)}/items", headers=admin_headers, json=body)
    assert r.status_code == 201, r.text
    assert (r.json()["quantity"], r.json()["min_threshold"], r.json()["max_threshold"]) == ("0", "1.5", None)
    r = client.post(f"{_base(second_restaurant)}/items", headers=admin_headers,
                    json={**body, "name": "Long", "min_threshold": "1" * 41})
    assert r.status_code == 422


def test_sku_is_unique_per_restaurant_only(client, admin_headers, second_restaurant):
    _item(client, admin_headers, second_restaurant, sku="DUP-1")
    r = client.post(f"{_base(second_restaurant)}/items", headers=admin_headers,
                    json={"name": "Y", "category": "Dry", "unit": "kg", "sku": "DUP-1"})
    assert r.status_code == 409
    other = t8._new_restaurant(client, admin_headers, "SKU Neighbour")
    _item(client, admin_headers, other, sku="DUP-1")


def test_edit_item_uses_versions_and_never_changes_stock(client, admin_headers, second_restaurant):
    item = _item(client, admin_headers, second_restaurant, opening_quantity="10")
    url = f"{_base(second_restaurant)}/items/{item['id']}"
    r = client.patch(url, headers=admin_headers, json={"expected_version": item["version"], "min_threshold": "11",
                                                       "supplier_name": "New Supplier"})
    assert r.status_code == 200 and r.json()["level"] == "low" and r.json()["quantity"] == "10"
    stale = client.patch(url, headers=admin_headers, json={"expected_version": item["version"], "name": "Old"})
    assert stale.status_code == 409 and "changed by someone else" in stale.json()["detail"]
    assert client.patch(url, headers=admin_headers, json={"expected_version": r.json()["version"], "unit": "g"}
                        ).status_code == 422
    off = client.patch(url, headers=admin_headers, json={"expected_version": r.json()["version"], "is_active": False})
    assert off.json()["is_active"] is False and off.json()["level"] is None
    assert item["id"] not in [i["id"] for i in client.get(f"{_base(second_restaurant)}/items",
                                                          headers=admin_headers).json()]
    assert _move(client, admin_headers, second_restaurant, item["id"], "received", "1").status_code == 409


# --- Stock movements ----------------------------------------------------------------------------

def test_receive_waste_adjust_and_count(client, admin_headers, second_restaurant, db):
    item = _item(client, admin_headers, second_restaurant, unit="kg", min_threshold="1")
    iid, rid = item["id"], second_restaurant
    r = _move(client, admin_headers, rid, iid, "received", "5", purchase_reference="INV-778", reason=None)
    assert r.status_code == 201 and (r.json()["change"], r.json()["balance_after"]) == ("+5", "5")
    assert r.json()["purchase_reference"] == "INV-778"
    assert _move(client, admin_headers, rid, iid, "received", "500", unit="g").json()["balance_after"] == "5.5"
    assert _move(client, admin_headers, rid, iid, "wastage", "250", unit="g", reason="Damp").json()["change"] == "-0.25"
    assert _move(client, admin_headers, rid, iid, "adjustment", "-0.25", reason="Spill").json()["balance_after"] == "5"
    version = _get(client, admin_headers, rid, iid)["version"]
    r = _move(client, admin_headers, rid, iid, "correction", "4.2", reason="Weekly count", expected_version=version)
    assert (r.json()["change"], r.json()["balance_after"]) == ("-0.8", "4.2")
    history = client.get(f"{_base(rid)}/movements?item_id={iid}", headers=admin_headers).json()
    assert [m["movement_type"] for m in history] == ["correction", "adjustment", "wastage", "received", "received"]
    assert all(m["actor_label"] for m in history)
    stored = db.query(models.InventoryItem).get(iid)
    db.refresh(stored)
    assert stored.quantity_micro == 4_200_000


@pytest.mark.parametrize("movement_type, quantity, reason, status, detail", [
    ("wastage", "1", None, 422, "reason"), ("adjustment", "2", None, 422, "reason"),
    ("wastage", "50", "too much", 409, "below zero"), ("adjustment", "-50", "too much", 409, "below zero"),
    ("received", "-1", None, 422, "negative"), ("adjustment", "0", "x", 422, "zero"),
    ("usage", "1", "x", 422, "movement_type"), ("reversal", "1", "x", 422, "movement_type"),
    ("correction", "3", "count", 422, "version"),
])
def test_invalid_movements_change_nothing(client, admin_headers, second_restaurant, movement_type, quantity, reason,
                                          status, detail):
    item = _item(client, admin_headers, second_restaurant, opening_quantity="3")
    r = _move(client, admin_headers, second_restaurant, item["id"], movement_type, quantity, reason=reason)
    assert r.status_code == status and detail in r.text, r.text
    assert _get(client, admin_headers, second_restaurant, item["id"])["quantity"] == "3"


def test_stale_stock_count_is_refused(client, admin_headers, second_restaurant):
    item = _item(client, admin_headers, second_restaurant, opening_quantity="3")
    _move(client, admin_headers, second_restaurant, item["id"], "received", "1")
    r = _move(client, admin_headers, second_restaurant, item["id"], "correction", "2", reason="count",
              expected_version=item["version"])
    assert r.status_code == 409 and _get(client, admin_headers, second_restaurant, item["id"])["quantity"] == "4"


def test_concurrent_removals_never_go_below_zero(db, client, admin_headers, second_restaurant):
    item = _item(client, admin_headers, second_restaurant, opening_quantity="1")
    actor = SimpleNamespace(auth_method="session", admin_user_id=None)
    stale = db.get(models.InventoryItem, item["id"])                 # both "saw" 1 kg
    inventory.record_movement(db, second_restaurant, stale.id, "wastage", "0.8", "kg", "a", actor)
    with pytest.raises(inventory.InventoryError, match="below zero"):
        inventory.record_movement(db, second_restaurant, stale.id, "wastage", "0.8", "kg", "b", actor)
    db.expire_all()
    assert db.get(models.InventoryItem, item["id"]).quantity_micro == 200_000
    assert db.query(models.StockMovement).filter_by(inventory_item_id=item["id"], movement_type="wastage").count() == 1


def test_concurrent_deliveries_both_count(db, client, admin_headers, second_restaurant):
    item = _item(client, admin_headers, second_restaurant)
    actor = SimpleNamespace(auth_method="session", admin_user_id=None)
    session_b = SessionLocal()
    try:
        inventory.record_movement(db, second_restaurant, item["id"], "received", "2", "kg", None, actor)
        inventory.record_movement(session_b, second_restaurant, item["id"], "received", "3", "kg", None, actor)
    finally:
        session_b.close()
    assert _get(client, admin_headers, second_restaurant, item["id"])["quantity"] == "5"


def test_reversal_rules(client, admin_headers, second_restaurant):
    rid = second_restaurant
    item = _item(client, admin_headers, rid)
    received = _move(client, admin_headers, rid, item["id"], "received", "4").json()
    url = f"{_base(rid)}/movements/{received['id']}/reverse"
    assert client.post(url, headers=admin_headers, json={"reason": ""}).status_code == 422
    r = client.post(url, headers=admin_headers, json={"reason": "Delivery entered twice"})
    assert r.status_code == 201 and (r.json()["change"], r.json()["balance_after"]) == ("-4", "0")
    assert r.json()["reverses_movement_id"] == received["id"]
    again = client.post(url, headers=admin_headers, json={"reason": "again"})
    assert again.status_code == 409 and "already been reversed" in again.text
    assert client.post(f"{_base(rid)}/movements/{r.json()['id']}/reverse", headers=admin_headers,
                       json={"reason": "x"}).status_code == 409
    history = client.get(f"{_base(rid)}/movements?item_id={item['id']}", headers=admin_headers).json()
    assert len(history) == 2 and history[1]["reversed_by_movement_id"] == r.json()["id"]   # nothing deleted


def test_reversing_a_receipt_that_was_used_is_refused(client, admin_headers, second_restaurant):
    rid = second_restaurant
    item = _item(client, admin_headers, rid)
    received = _move(client, admin_headers, rid, item["id"], "received", "4").json()
    _move(client, admin_headers, rid, item["id"], "wastage", "3", reason="spoiled")
    r = client.post(f"{_base(rid)}/movements/{received['id']}/reverse", headers=admin_headers, json={"reason": "x"})
    assert r.status_code == 409 and _get(client, admin_headers, rid, item["id"])["quantity"] == "1"


def test_only_the_latest_stock_count_can_be_reversed(client, admin_headers, second_restaurant):
    rid = second_restaurant
    item = _item(client, admin_headers, rid, opening_quantity="5")
    [count] = client.get(f"{_base(rid)}/movements?item_id={item['id']}", headers=admin_headers).json()
    _move(client, admin_headers, rid, item["id"], "received", "1")
    r = client.post(f"{_base(rid)}/movements/{count['id']}/reverse", headers=admin_headers, json={"reason": "x"})
    assert r.status_code == 409 and "latest movement" in r.text


# --- Low-stock alerts -----------------------------------------------------------------------------

def test_low_and_out_alerts_are_sent_once_and_rearm_after_restock(client, admin_headers, second_restaurant, outbox):
    rid = second_restaurant
    owner = t8._staff(rid, "owner")
    t8._staff(rid, "kitchen_staff")                                 # can't manage: not emailed
    item = _item(client, admin_headers, rid, name="Basmati rice", opening_quantity="10", min_threshold="3",
                 supplier_name="Rice Ltd")
    alerts = lambda: [e for e in outbox if "Basmati rice" in e["subject"]]   # noqa: E731

    _move(client, admin_headers, rid, item["id"], "wastage", "6", reason="x")        # 4: fine
    assert alerts() == []
    _move(client, admin_headers, rid, item["id"], "wastage", "1", reason="x")        # 3: low
    _move(client, admin_headers, rid, item["id"], "wastage", "1", reason="x")        # 2: still low
    assert [(e["to"], "running low" in e["subject"]) for e in alerts()] == [(owner, True)]
    body = alerts()[0]["text"]
    assert "Recorded stock: 2 kg" not in body and "Recorded stock: 3 kg" in body and "Rice Ltd" in body
    assert "does not place purchase orders" in body
    assert _move(client, admin_headers, rid, item["id"], "wastage", "3", reason="x").status_code == 409  # only 2
    _move(client, admin_headers, rid, item["id"], "wastage", "2", reason="x")        # 0: out
    assert len(alerts()) == 2 and "out of stock" in alerts()[1]["subject"].lower()
    _move(client, admin_headers, rid, item["id"], "received", "1")                   # 1: low again, no email
    assert len(alerts()) == 2
    _move(client, admin_headers, rid, item["id"], "received", "9")                   # 10: fine -> re-armed
    _move(client, admin_headers, rid, item["id"], "wastage", "8", reason="x")        # 2: low -> alert again
    assert len(alerts()) == 3
    assert {(e["key"] or "").startswith(f"inventory-alert-{item['id']}-") for e in alerts()} == {True}


def test_alerts_respect_the_hourly_cap_and_missing_email_config(client, admin_headers, second_restaurant, outbox,
                                                                monkeypatch, db):
    rid = second_restaurant
    t8._staff(rid, "manager")
    monkeypatch.setattr(inventory, "MAX_ALERT_EMAILS_PER_RESTAURANT_PER_HOUR", 1)
    a = _item(client, admin_headers, rid, opening_quantity="1", min_threshold="0.5")
    b = _item(client, admin_headers, rid, opening_quantity="1", min_threshold="0.5")
    _move(client, admin_headers, rid, a["id"], "wastage", "1", reason="x")
    _move(client, admin_headers, rid, b["id"], "wastage", "1", reason="x")
    assert len(outbox) == 1
    monkeypatch.setattr(config, "RESEND_API_KEY", "")
    monkeypatch.setattr(inventory, "MAX_ALERT_EMAILS_PER_RESTAURANT_PER_HOUR", 50)
    c = _item(client, admin_headers, rid, opening_quantity="1")
    _move(client, admin_headers, rid, c["id"], "wastage", "1", reason="x")
    assert len(outbox) == 1


def test_low_and_out_lists_and_summary(client, admin_headers, second_restaurant):
    rid = second_restaurant
    low = _item(client, admin_headers, rid, opening_quantity="1", min_threshold="2")
    out = _item(client, admin_headers, rid, min_threshold="2")
    ok = _item(client, admin_headers, rid, opening_quantity="9", min_threshold="2", name="Sugar")
    ids = lambda q: [i["id"] for i in client.get(f"{_base(rid)}/items?{q}", headers=admin_headers).json()]  # noqa
    assert ids("level=low") == [low["id"]] and ids("level=out") == [out["id"]]
    assert set(ids("level=attention")) == {low["id"], out["id"]} and ids("level=ok") == [ok["id"]]
    assert ids("q=sugar") == [ok["id"]]
    s = client.get(f"{_base(rid)}/summary", headers=admin_headers).json()
    assert (s["active_items"], s["low"], s["out"]) == (3, 1, 1)


# --- Recipes, availability, orders -------------------------------------------------------------------

def _pie_setup(client, admin_headers, db, rid):
    flour = _item(client, admin_headers, rid, name="Pie flour", unit="kg", opening_quantity="1", min_threshold="0.2")
    eggs = _item(client, admin_headers, rid, name="Eggs", unit="piece", opening_quantity="12", min_threshold="0")
    pie = _menu_item(db, rid, "Pie")
    r = _recipe(client, admin_headers, rid, pie.id, [{"inventory_item_id": flour["id"], "quantity": "150",
                                                       "unit": "g"},
                                                      {"inventory_item_id": eggs["id"], "quantity": 2}])
    assert r.status_code == 200, r.text
    assert [(line["per_portion_in_item_unit"], line["item_unit"]) for line in r.json()["recipe"]] == \
           [("0.15", "kg"), ("2", "pieces")]
    assert r.json()["portions_in_stock"] == 6
    return flour, eggs, pie


def test_recipe_validation(client, admin_headers, db, second_restaurant):
    rid = second_restaurant
    flour = _item(client, admin_headers, rid)
    milk = _item(client, admin_headers, rid, unit="litre")
    pie = _menu_item(db, rid)
    bad = [([{"inventory_item_id": flour["id"], "quantity": "1", "unit": "ml"}], 422),
           ([{"inventory_item_id": flour["id"], "quantity": "0"}], 422),
           ([{"inventory_item_id": flour["id"], "quantity": "1"}, {"inventory_item_id": flour["id"], "quantity": 2}],
            422),
           ([{"inventory_item_id": 999999, "quantity": "1"}], 404)]
    for lines, status in bad:
        assert _recipe(client, admin_headers, rid, pie.id, lines).status_code == status, lines
    other = t8._new_restaurant(client, admin_headers, "Recipe Neighbour")
    foreign = _item(client, admin_headers, other)
    assert _recipe(client, admin_headers, rid, pie.id, [{"inventory_item_id": foreign["id"], "quantity": "1"}]
                   ).status_code == 404
    assert _recipe(client, admin_headers, other, pie.id, [{"inventory_item_id": foreign["id"], "quantity": "1"}]
                   ).status_code == 404
    ok = _recipe(client, admin_headers, rid, pie.id, [{"inventory_item_id": milk["id"], "quantity": "200",
                                                       "unit": "ml"}])
    assert ok.json()["recipe"][0]["per_portion_in_item_unit"] == "0.2"
    assert _recipe(client, admin_headers, rid, pie.id, []).json()["recipe"] == []           # removed


def test_nothing_is_deducted_when_an_order_is_received(client, admin_headers, db, second_restaurant):
    rid = second_restaurant
    flour, eggs, pie = _pie_setup(client, admin_headers, db, rid)
    conv = t12._conversation(db, rid)
    result = t12._handler(db, rid, conv)(orders.PLACE_ORDER_TOOL,                # the AI's real ordering tool
                                         t12._order_args(items=[{"item": "Pie", "quantity": 2}]))
    assert result["status"] == "received"
    assert _get(client, admin_headers, rid, flour["id"])["quantity"] == "1"
    assert db.query(models.StockMovement).filter_by(restaurant_id=rid, movement_type="usage").count() == 0


def test_accepting_an_order_deducts_exactly_once(client, admin_headers, db, second_restaurant):
    rid = second_restaurant
    flour, eggs, pie = _pie_setup(client, admin_headers, db, rid)
    soup = _menu_item(db, rid, "Soup of the day")                     # no recipe
    order = _order(db, rid, [(pie, 2), (soup, 1)])
    assert _status(client, admin_headers, rid, order.id, "accepted", "new").status_code == 200
    assert _get(client, admin_headers, rid, flour["id"])["quantity"] == "0.7"
    assert _get(client, admin_headers, rid, eggs["id"])["quantity"] == "8"
    usage = client.get(f"{_base(rid)}/movements?movement_type=usage", headers=admin_headers).json()
    assert sorted((m["item_name"], m["change"], m["order_id"]) for m in usage) == \
           [("Eggs", "-4", order.id), ("Pie flour", "-0.3", order.id)]
    [deduction] = client.get(f"{_base(rid)}/order-deductions", headers=admin_headers).json()
    assert (deduction["order_id"], deduction["status"], deduction["unmapped_items"]) == \
           (order.id, "deducted", ["Soup of the day"])
    # retries and repeated status changes: still once
    assert _status(client, admin_headers, rid, order.id, "accepted", "new").status_code == 409
    for to, frm in (("preparing", "accepted"), ("ready", "preparing"), ("completed", "ready")):
        assert _status(client, admin_headers, rid, order.id, to, frm).status_code == 200
    assert inventory.on_order_status_change(db, order.id, "new", "accepted", "system", None) == []
    db.commit()
    assert _get(client, admin_headers, rid, flour["id"])["quantity"] == "0.7"
    assert db.query(models.StockMovement).filter_by(order_id=order.id, movement_type="usage").count() == 2


def test_order_usage_may_go_negative_and_is_flagged(client, admin_headers, db, second_restaurant):
    rid = second_restaurant
    flour, eggs, pie = _pie_setup(client, admin_headers, db, rid)
    order = _order(db, rid, [(pie, 10)])
    assert _status(client, admin_headers, rid, order.id, "accepted", "new").status_code == 200
    assert _get(client, admin_headers, rid, eggs["id"])["quantity"] == "-8"
    assert _get(client, admin_headers, rid, eggs["id"])["level"] == "out"


def test_cancel_before_cooking_restores_stock_but_not_after(client, admin_headers, db, second_restaurant):
    rid = second_restaurant
    flour, eggs, pie = _pie_setup(client, admin_headers, db, rid)
    early = _order(db, rid, [(pie, 1)])
    _status(client, admin_headers, rid, early.id, "accepted", "new")
    assert _status(client, admin_headers, rid, early.id, "cancelled", "accepted").status_code == 200
    assert _get(client, admin_headers, rid, eggs["id"])["quantity"] == "12"
    reversals = client.get(f"{_base(rid)}/movements?movement_type=reversal", headers=admin_headers).json()
    assert len(reversals) == 2 and all(m["order_id"] == early.id for m in reversals)
    late = _order(db, rid, [(pie, 1)])
    _status(client, admin_headers, rid, late.id, "accepted", "new")
    _status(client, admin_headers, rid, late.id, "preparing", "accepted")
    _status(client, admin_headers, rid, late.id, "cancelled", "preparing")
    assert _get(client, admin_headers, rid, eggs["id"])["quantity"] == "10"        # food was made: stays used
    never = _order(db, rid, [(pie, 1)])
    _status(client, admin_headers, rid, never.id, "cancelled", "new")
    assert _get(client, admin_headers, rid, eggs["id"])["quantity"] == "10"
    statuses = {d["order_id"]: d["status"] for d in
                client.get(f"{_base(rid)}/order-deductions", headers=admin_headers).json()}
    assert statuses == {early.id: "restored", late.id: "deducted"}


def test_a_wrong_order_deduction_is_corrected_by_reversal(client, admin_headers, db, second_restaurant):
    rid = second_restaurant
    flour, eggs, pie = _pie_setup(client, admin_headers, db, rid)
    order = _order(db, rid, [(pie, 1)])
    _status(client, admin_headers, rid, order.id, "accepted", "new")
    usage = next(m for m in client.get(f"{_base(rid)}/movements?movement_type=usage", headers=admin_headers).json()
                 if m["item_name"] == "Eggs")
    r = client.post(f"{_base(rid)}/movements/{usage['id']}/reverse", headers=admin_headers,
                    json={"reason": "Recipe used no eggs this time"})
    assert r.status_code == 201 and _get(client, admin_headers, rid, eggs["id"])["quantity"] == "12"
    _status(client, admin_headers, rid, order.id, "cancelled", "accepted")             # restore skips eggs
    assert _get(client, admin_headers, rid, eggs["id"])["quantity"] == "12"
    assert _get(client, admin_headers, rid, flour["id"])["quantity"] == "1"


def test_recipe_changes_never_touch_past_orders(client, admin_headers, db, second_restaurant):
    rid = second_restaurant
    flour, eggs, pie = _pie_setup(client, admin_headers, db, rid)
    order = _order(db, rid, [(pie, 1)])
    _status(client, admin_headers, rid, order.id, "accepted", "new")
    _recipe(client, admin_headers, rid, pie.id, [{"inventory_item_id": eggs["id"], "quantity": 5}])
    assert _get(client, admin_headers, rid, eggs["id"])["quantity"] == "10"


def test_availability_controls_the_ai_and_online_ordering(client, admin_headers, db, second_restaurant):
    rid = second_restaurant
    flour, eggs, pie = _pie_setup(client, admin_headers, db, rid)
    _menu_item(db, rid, "Chips", 3.0, "Sides")
    from app.knowledge import build_restaurant_context
    assert "SOLD OUT" not in build_restaurant_context(db, rid)
    r = client.post(f"{_base(rid)}/menu/{pie.id}/availability", headers=admin_headers,
                    json={"availability": "sold_out"})
    assert r.status_code == 200 and r.json()["effective"] == "sold_out"
    db.expire_all()
    context = build_restaurant_context(db, rid)
    assert "Pie: £9.00 [SOLD OUT" in context and "Chips: £3.00\n" in context + "\n"
    conv = t12._conversation(db, rid)
    handler = t12._handler(db, rid, conv)
    result = handler(orders.PLACE_ORDER_TOOL, t12._order_args(items=[{"item": "Pie", "quantity": 1}]))
    assert result["status"] == "rejected" and "Not available to order right now: Pie" in result["reason"]
    assert handler(orders.PLACE_ORDER_TOOL, t12._order_args(items=[{"item": "Chips", "quantity": 1}])
                   )["status"] == "received"
    client.post(f"{_base(rid)}/menu/{pie.id}/availability", headers=admin_headers, json={"availability": "available"})
    # stock-based: eggs recorded as out -> availability uncertain, not promised, not orderable
    version = _get(client, admin_headers, rid, eggs["id"])["version"]
    _move(client, admin_headers, rid, eggs["id"], "correction", "1", reason="count", expected_version=version)
    menu = {m["name"]: m for m in client.get(f"{_base(rid)}/menu", headers=admin_headers).json()}
    assert (menu["Pie"]["effective"], menu["Pie"]["portions_in_stock"]) == ("uncertain", 0)
    assert "Eggs" in menu["Pie"]["reason"] and menu["Chips"]["portions_in_stock"] is None
    db.expire_all()
    assert "Pie: £9.00 [MAY BE UNAVAILABLE" in build_restaurant_context(db, rid)
    conv2 = t12._conversation(db, rid)
    assert t12._handler(db, rid, conv2)(orders.PLACE_ORDER_TOOL, t12._order_args(
        items=[{"item": "Pie", "quantity": 1}]))["status"] == "rejected"
    assert client.post(f"{_base(rid)}/menu/{pie.id}/availability", headers=admin_headers,
                       json={"availability": "maybe"}).status_code == 422


def test_ai_order_rule_mentions_sold_out():
    assert "SOLD OUT or MAY BE" in llm._ORDER_RULE and "never offer them" in llm._ORDER_RULE


# --- AI inventory assistant --------------------------------------------------------------------------

class ScriptedGemini:
    """Returns the given steps in order: ("call", name, args) or ("text", reply). Records results."""

    def __init__(self, monkeypatch, steps):
        self.steps, self.configs, self.results = list(steps), [], []
        monkeypatch.setattr(llm.client.models, "generate_content", self)

    def __call__(self, model, contents, config):
        self.configs.append(config)
        last = contents[-1].parts[0]
        if getattr(last, "function_response", None) is not None:
            self.results.append((last.function_response.name, dict(last.function_response.response)))
        kind, *rest = self.steps.pop(0)
        if kind == "call":
            return SimpleNamespace(text=None, function_calls=[SimpleNamespace(name=rest[0], args=rest[1])],
                                   candidates=[SimpleNamespace(content=SimpleNamespace(role="model", parts=[]))])
        return SimpleNamespace(text=rest[0], function_calls=[], candidates=[])

    def declared(self):
        return {d.name for t in self.configs[0].tools for d in t.function_declarations}


def _ask(c, rid, question="What's running low?"):
    return c.post(f"{_base(rid)}/assistant", headers=getattr(c, "_h", {}), json={"question": question})


def test_assistant_answers_from_real_data_only(client, admin_headers, monkeypatch, second_restaurant):
    rid = second_restaurant
    _item(client, admin_headers, rid, name="Butter", opening_quantity="0.5", min_threshold="1", supplier_name="Dairy Co")
    _item(client, admin_headers, rid, name="Cream", min_threshold="1")
    _item(client, admin_headers, rid, name="Salt", opening_quantity="5", min_threshold="1")
    other = t8._new_restaurant(client, admin_headers, "Assistant Neighbour")
    _item(client, admin_headers, other, name="Neighbour Truffles", min_threshold="5")
    gemini = ScriptedGemini(monkeypatch, [("call", "inventory_overview", {}), ("text", "Butter is low; cream is out.")])
    r = client.post(f"{_base(rid)}/assistant", headers=admin_headers, json={"question": "What's running low?"})
    assert r.status_code == 200 and r.json() == {"reply": "Butter is low; cream is out.", "proposals": []}
    [(name, result)] = gemini.results
    assert (result["low_count"], result["out_of_stock_count"]) == (1, 1)
    assert result["low"][0]["recorded_quantity"] == "0.5 kg" and result["low"][0]["supplier"] == "Dairy Co"
    assert result["out_of_stock"][0]["supplier"] == "not recorded"
    assert result["out_of_stock"][0]["cost_per_unit"] == "not recorded"
    assert "Truffles" not in json.dumps(result)
    prompt = gemini.configs[0].system_instruction
    assert "Never invent" in prompt and "does not place purchase orders" in prompt


def test_assistant_reports_receipts_and_order_usage(client, admin_headers, db, monkeypatch, second_restaurant):
    rid = second_restaurant
    flour, eggs, pie = _pie_setup(client, admin_headers, db, rid)
    _move(client, admin_headers, rid, flour["id"], "received", "2", purchase_reference="PO-1")
    order = _order(db, rid, [(pie, 2), (_menu_item(db, rid, "Mystery"), 1)])
    _status(client, admin_headers, rid, order.id, "accepted", "new")
    gemini = ScriptedGemini(monkeypatch, [("call", "recent_stock_movements", {"movement_type": "received"}),
                                          ("call", "order_ingredient_usage", {"days": 1}), ("text", "Done.")])
    client.post(f"{_base(rid)}/assistant", headers=admin_headers, json={"question": "What came in and was used?"})
    received, used = gemini.results[0][1], gemini.results[1][1]
    assert [m["change"] for m in received["movements"]] == ["+2 kg"]
    assert sorted((u["item"], u["used"]) for u in used["used"]) == [("Eggs", "4 pieces"), ("Pie flour", "0.3 kg")]
    assert used["orders_with_items_without_recipe"] == 1


def test_assistant_proposes_but_never_applies_changes(client, admin_headers, monkeypatch, second_restaurant, db):
    rid = second_restaurant
    item = _item(client, admin_headers, rid, name="Tomatoes", opening_quantity="2")
    ScriptedGemini(monkeypatch, [("call", "propose_stock_movement",
                                  {"item_name": "tomatoes", "movement_type": "received", "quantity": "5",
                                   "unit": "kg", "reason": "Morning delivery"}),
                                 ("text", "Press Confirm to record it.")])
    r = client.post(f"{_base(rid)}/assistant", headers=admin_headers, json={"question": "We got 5kg tomatoes"})
    [proposal] = r.json()["proposals"]
    assert (proposal["inventory_item_id"], proposal["movement_type"], proposal["quantity"]) == (item["id"],
                                                                                               "received", "5")
    assert _get(client, admin_headers, rid, item["id"])["quantity"] == "2"             # nothing applied
    confirm = _move(client, admin_headers, rid, item["id"], proposal["movement_type"], proposal["quantity"],
                    unit=proposal["unit"], reason=proposal["reason"], from_assistant=True)
    assert confirm.status_code == 201 and _get(client, admin_headers, rid, item["id"])["quantity"] == "7"
    audit = db.query(models.AuditEvent).filter_by(action="inventory.movement_recorded").all()
    assert any(json.loads(a.details)["via"] == "assistant_proposal" for a in audit)


@pytest.mark.parametrize("args, reason", [
    ({"item_name": "nothing", "movement_type": "received", "quantity": "1", "reason": "x"}, "No single"),
    ({"item_name": "Onions", "movement_type": "correction", "quantity": "1", "reason": "x"}, "Only received"),
    ({"item_name": "Onions", "movement_type": "received", "quantity": "1", "unit": "ml", "reason": "x"}, "converted"),
    ({"item_name": "Onions", "movement_type": "wastage", "quantity": "1", "reason": ""}, "reason"),
])
def test_bad_proposals_are_rejected(client, admin_headers, monkeypatch, second_restaurant, args, reason):
    _item(client, admin_headers, second_restaurant, name="Onions")
    gemini = ScriptedGemini(monkeypatch, [("call", "propose_stock_movement", args), ("text", "Sorry.")])
    r = client.post(f"{_base(second_restaurant)}/assistant", headers=admin_headers, json={"question": "q"})
    assert r.json()["proposals"] == [] and gemini.results[0][1]["status"] == "rejected"
    assert reason in gemini.results[0][1]["reason"]


def test_read_only_roles_get_no_proposal_tool(staff, monkeypatch, second_restaurant):
    c, _ = staff(second_restaurant, "accountant")
    gemini = ScriptedGemini(monkeypatch, [("text", "Here you go.")])
    assert c.post(f"{_base(second_restaurant)}/assistant", json={"question": "low?"}).status_code == 200
    assert "propose_stock_movement" not in gemini.declared()
    assert "can only read inventory" in gemini.configs[0].system_instruction
    k, _ = staff(second_restaurant, "kitchen_staff")
    gemini = ScriptedGemini(monkeypatch, [("text", "ok")])
    k.post(f"{_base(second_restaurant)}/assistant", json={"question": "low?"})
    assert "propose_stock_movement" in gemini.declared()


def test_assistant_failure_changes_nothing(client, admin_headers, monkeypatch, second_restaurant):
    def boom(**kwargs):
        raise RuntimeError("down")
    monkeypatch.setattr(llm.client.models, "generate_content", boom)
    r = client.post(f"{_base(second_restaurant)}/assistant", headers=admin_headers, json={"question": "low?"})
    assert r.status_code == 502 and "Nothing was changed" in r.json()["detail"]


# --- Permissions and tenancy ----------------------------------------------------------------------------

ROLE_MATRIX = {  # role: (view, stock, manage)
    "owner": (True, True, True), "manager": (True, True, True), "kitchen_staff": (True, True, False),
    "accountant": (True, False, False), "front_desk": (False, False, False), "waiter": (False, False, False),
}


@pytest.mark.parametrize("role", sorted(ROLE_MATRIX))
def test_every_role(staff, client, admin_headers, db, second_restaurant, role, monkeypatch):
    rid = second_restaurant
    item = _item(client, admin_headers, rid, opening_quantity="5")
    pie = _menu_item(db, rid)
    c, _ = staff(rid, role)
    view, stock, manage = ROLE_MATRIX[role]
    expect = lambda allowed, ok: ok if allowed else 403   # noqa: E731
    assert c.get(f"{_base(rid)}/items").status_code == expect(view, 200)
    assert c.get(f"{_base(rid)}/movements").status_code == expect(view, 200)
    assert c.get(f"{_base(rid)}/menu").status_code == expect(view, 200)
    ScriptedGemini(monkeypatch, [("text", "ok")])
    assert c.post(f"{_base(rid)}/assistant", json={"question": "q"}).status_code == expect(view, 200)
    assert _move(c, {}, rid, item["id"], "received", "1").status_code == expect(stock, 201)
    assert c.post(f"{_base(rid)}/menu/{pie.id}/availability", json={"availability": "sold_out"}
                  ).status_code == expect(stock, 200)
    assert c.post(f"{_base(rid)}/items", json={"name": "N", "category": "C", "unit": "g"}
                  ).status_code == expect(manage, 201)
    assert _recipe(c, {}, rid, pie.id, []).status_code == expect(manage, 200)
    if view:
        assert c.get(f"{_base(rid)}/summary").json()["can_record_stock"] is stock


def test_platform_support_is_read_only(staff, client, admin_headers, second_restaurant):
    rid = second_restaurant
    item = _item(client, admin_headers, rid, opening_quantity="5")
    c, _ = staff(rid, platform_role="support_admin")
    assert c.get(f"{_base(rid)}/items").status_code == 200
    s = c.get(f"{_base(rid)}/summary").json()
    assert (s["can_record_stock"], s["can_manage"]) == (False, False)
    assert _move(c, {}, rid, item["id"], "received", "1").status_code == 403
    assert c.patch(f"{_base(rid)}/items/{item['id']}", json={"expected_version": 1, "name": "x"}).status_code == 403


def test_unauthenticated_and_missing_csrf(client, staff, admin_headers, second_restaurant):
    rid = second_restaurant
    item = _item(client, admin_headers, rid, opening_quantity="5")
    assert client.get(f"{_base(rid)}/items").status_code == 401
    assert _move(client, {}, rid, item["id"], "received", "1").status_code == 401
    c, _ = staff(rid, "owner")
    del c.headers["X-CSRF-Token"]
    assert _move(c, {}, rid, item["id"], "received", "1").status_code == 403
    assert _get(client, admin_headers, rid, item["id"])["quantity"] == "5"


def test_another_restaurants_inventory_is_invisible(staff, client, admin_headers, db, second_restaurant):
    rid = second_restaurant
    item = _item(client, admin_headers, rid, opening_quantity="5")
    movement = client.get(f"{_base(rid)}/movements?item_id={item['id']}", headers=admin_headers).json()[0]
    pie = _menu_item(db, rid)
    other = t8._new_restaurant(client, admin_headers, "Inventory Neighbour")
    c, _ = staff(other, "owner")
    assert c.get(f"{_base(rid)}/items").status_code == 404
    assert c.get(f"{_base(other)}/items").json() == []
    assert c.get(f"{_base(other)}/movements?item_id={item['id']}").json() == []
    assert _move(c, {}, other, item["id"], "received", "1").status_code == 404
    assert c.patch(f"{_base(other)}/items/{item['id']}", json={"expected_version": 1, "name": "x"}).status_code == 404
    assert c.post(f"{_base(other)}/movements/{movement['id']}/reverse", json={"reason": "x"}).status_code == 404
    assert c.post(f"{_base(other)}/menu/{pie.id}/availability", json={"availability": "sold_out"}).status_code == 404
    assert _recipe(c, {}, other, pie.id, []).status_code == 404
    assert _get(client, admin_headers, rid, item["id"])["quantity"] == "5"


def test_audit_log_has_ids_not_free_text(client, admin_headers, db, second_restaurant):
    rid = second_restaurant
    item = _item(client, admin_headers, rid)
    _move(client, admin_headers, rid, item["id"], "received", "1", reason="SECRET supplier deal")
    actions = {a.action: a.details for a in db.query(models.AuditEvent).filter(
        models.AuditEvent.action.like("inventory.%")).all()}
    assert {"inventory.item_created", "inventory.movement_recorded"} <= set(actions)
    assert "SECRET" not in json.dumps(actions)


# --- Existing features still work -------------------------------------------------------------------

def test_orders_without_recipes_work_as_before(client, admin_headers, db, second_restaurant, outbox):
    rid = second_restaurant
    t12._menu(db, rid)
    order = t12._place(db, rid)
    for to, frm in (("accepted", "new"), ("preparing", "accepted"), ("ready", "preparing"), ("completed", "ready")):
        assert _status(client, admin_headers, rid, order.id, to, frm).status_code == 200
    assert db.query(models.StockMovement).filter_by(restaurant_id=rid).count() == 0
    [deduction] = client.get(f"{_base(rid)}/order-deductions", headers=admin_headers).json()
    assert sorted(deduction["unmapped_items"]) == ["Fish and Chips", "Lemonade"]
    menu = client.get(f"/admin/restaurant/{rid}/menu", headers=admin_headers).json()
    assert {m["availability"] for m in menu} == {"available"}
