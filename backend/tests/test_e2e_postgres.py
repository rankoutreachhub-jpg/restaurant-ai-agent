"""
Receptionist Task 17 — cross-module behaviour that only PostgreSQL (the
production database) enforces: foreign-key cascades and SET NULL when a
menu item with a recipe and past orders is deleted, plus the order ->
inventory -> overview chain, on a fresh migrated schema.
Runs when PHASE1_TEST_POSTGRES_URL points at a disposable local database.
"""

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import sessionmaker

from app import inventory, models, onboarding_status, operations, orders

URL = os.environ.get("PHASE1_TEST_POSTGRES_URL")
pytestmark = pytest.mark.skipif(not URL, reason="PHASE1_TEST_POSTGRES_URL not set (disposable local PostgreSQL)")
SYSTEM = SimpleNamespace(auth_method="system", admin_user_id=None)


@pytest.fixture(scope="module")
def pg(tmp_path_factory):
    engine = sa.create_engine(URL)
    with engine.begin() as conn:
        conn.execute(sa.text("DROP SCHEMA public CASCADE"))
        conn.execute(sa.text("CREATE SCHEMA public"))
    env = dict(os.environ, DATABASE_URL=URL, GEMINI_API_KEY="AIzaPGTEST", ADMIN_API_KEY="pg-test-admin-key",
               LOG_DIR=str(tmp_path_factory.mktemp("pglogs")))
    result = subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"],
                            cwd=Path(__file__).resolve().parent.parent, env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr[-3000:]
    session = sessionmaker(bind=engine)()
    yield session
    session.close()
    engine.dispose()


def _restaurant(db, name):
    r = models.Restaurant(name=name, address="a", phone="p", email="e@example.com", map_link="m", seating_capacity=20)
    db.add(r)
    db.commit()
    return r


def test_order_inventory_overview_and_menu_deletion_on_postgres(pg):
    db = pg
    mine, theirs = _restaurant(db, "PG Mine"), _restaurant(db, "PG Theirs")
    pie = models.MenuItem(restaurant_id=mine.id, category="Mains", name="Pie", price=10)
    db.add(pie)
    db.commit()
    flour, _ = inventory.create_item(db, mine.id, {"name": "Flour", "category": "Dry", "unit": "kg",
                                                   "opening_quantity": "2", "min_threshold": "1"}, SYSTEM)
    inventory.set_recipe(db, mine.id, pie.id, [{"inventory_item_id": flour.id, "quantity": "500", "unit": "g"}])
    other_item, _ = inventory.create_item(db, theirs.id, {"name": "Theirs", "category": "Dry", "unit": "kg"}, SYSTEM)

    order = models.Order(restaurant_id=mine.id, channel="web", status="new", customer_name="A", phone="07700900001",
                         estimated_total=20, dedupe_key="pg-e2e-1")
    order.items.append(models.OrderItem(menu_item_id=pie.id, name="Pie", unit_price=10, quantity=2))
    db.add(order)
    db.commit()
    event = orders.change_status(db, mine.id, order.id, "accepted", "new", actor_type="session",
                                 actor_admin_user_id=None)
    db.expire_all()
    assert db.get(models.InventoryItem, flour.id).quantity_micro == 1_000_000
    assert event.stock_alerts == [(flour.id, "low")]

    o = operations.overview(db, mine, operations.restaurant_time.today())
    assert o["live_orders"]["in_kitchen"] == 1 and [i["name"] for i in o["inventory"]["low"]] == ["Flour"]
    assert "Theirs" not in str(o)

    # Deleting the menu item: PostgreSQL cascades its recipe and keeps the order (menu link set to NULL).
    db.delete(db.get(models.MenuItem, pie.id))
    db.commit()
    db.expire_all()
    assert db.query(models.RecipeIngredient).filter_by(menu_item_id=pie.id).count() == 0
    [line] = db.get(models.Order, order.id).items
    assert line.menu_item_id is None and line.name == "Pie"
    orders.change_status(db, mine.id, order.id, "cancelled", "accepted", actor_type="session",
                         actor_admin_user_id=None)
    db.expire_all()
    assert db.get(models.InventoryItem, flour.id).quantity_micro == 2_000_000      # restored without the menu item
    statuses = onboarding_status.compute_onboarding_statuses(db, [mine, theirs])
    assert [s["restaurant_id"] for s in statuses] == [mine.id, theirs.id]
    assert db.get(models.InventoryItem, other_item.id).quantity_micro == 0
