"""
Inventory management (Receptionist Task 14).

Inventory items hold the stock of one ingredient or product for one
restaurant. Every change of stock is an append-only StockMovement:

  received    stock delivered (+)
  wastage     thrown away / spoiled (-)
  adjustment  a signed manual change with a reason (+/-)
  correction  a stock count: the counted quantity replaces the recorded one
  usage       ingredients used by a kitchen order (-), recorded automatically
  reversal    undoes one earlier movement (at most once per movement)

Nothing is ever deleted or edited in place: a mistake is fixed with a
reversal (or a correction), both of which stay in the history.

Quantities are exact integers in MILLIONTHS of the item's unit
(quantity_micro). Units: kg, g, litre, ml, piece. A quantity can be
entered in any unit of the same kind (g for a kg item, ml for a litre
item); it is converted exactly, and anything finer than a millionth of the
item's unit is refused rather than rounded.

Concurrency: every stock change is one atomic "UPDATE ... SET quantity =
quantity + delta ... RETURNING", so simultaneous deliveries both count and
a removal can't take stock below zero between a read and a write. A stock
count (correction) and item edits carry the item version the member of
staff saw and are refused (409) if it changed meanwhile.

Negative stock: refused for every staff movement. Order usage is the one
documented exception: once the kitchen has accepted an order the food is
being made, so usage is recorded even if the recorded stock is too low;
the item then shows a negative balance ("count this item"), which a stock
count (correction) fixes.

ORDER DEDUCTION RULES (app/orders.py calls these inside the status change,
in the same transaction):
  - Nothing is deducted when an order is received (status "new").
  - When the kitchen ACCEPTS an order, each order line with a recipe
    deducts (recipe quantity x portions) of every ingredient, summed per
    ingredient, exactly once: an OrderStockDeduction row keyed by order id
    and a unique (order, ingredient, type) constraint make retries and
    repeated status changes no-ops.
  - A line whose menu item has no recipe deducts nothing and is recorded
    as "stock use unknown" for that order; quantities are never guessed.
  - A recipe ingredient that staff have made INACTIVE is skipped (it is no
    longer tracked anywhere else either).
  - Cancelled straight after acceptance (accepted -> cancelled, nothing
    cooked yet): the usage is reversed automatically (reversal movements).
  - Cancelled while preparing or ready: the ingredients were used, so the
    usage stays; staff record any rescued stock as a normal movement.
  - Recipe changes never touch past orders.
  - Orders can't be edited after they are placed (Task 12); a wrong
    deduction is corrected by reversing that usage movement.

Low-stock alerts: an item is "low" at or below its minimum threshold and
"out" at or below zero. Staff who can manage inventory (owner, manager)
get ONE email when an item becomes low, and one more if it then runs out
(alert_level records what was last alerted). Restocking above the
threshold clears it, so the next drop alerts again. Emails go through
app/email_client.py with bounded retry, an idempotency key, and an hourly
per-restaurant cap; tests never send real email.
"""

import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Iterable, List, Optional, Tuple

from sqlalchemy import func, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from . import config, models
from . import staff_booking_notifications as sbn
from .audit import record_audit_event
from .database import SessionLocal
from .roles import INVENTORY_MANAGE

logger = logging.getLogger(__name__)

MICRO = 1_000_000
MAX_UNITS = Decimal("1000000000")          # 1e9 of a unit: far beyond any real stock

# unit -> (kind, size in the kind's smallest unit)
UNITS = {"kg": ("mass", 1000), "g": ("mass", 1), "litre": ("volume", 1000), "ml": ("volume", 1),
         "piece": ("count", 1)}
UNIT_LABELS = {"kg": "kg", "g": "g", "litre": "litre", "ml": "ml", "piece": "pieces"}
_ALIASES = {"kg": "kg", "kgs": "kg", "kilogram": "kg", "kilograms": "kg", "kilo": "kg", "kilos": "kg",
            "g": "g", "gram": "g", "grams": "g", "gramme": "g", "grammes": "g",
            "l": "litre", "litre": "litre", "litres": "litre", "liter": "litre", "liters": "litre",
            "ml": "ml", "millilitre": "ml", "millilitres": "ml", "milliliter": "ml", "milliliters": "ml",
            "piece": "piece", "pieces": "piece", "pc": "piece", "pcs": "piece", "each": "piece",
            "unit": "piece", "units": "piece", "item": "piece", "items": "piece"}

RECEIVED, ADJUSTMENT, WASTAGE, CORRECTION, USAGE, REVERSAL = (
    "received", "adjustment", "wastage", "correction", "usage", "reversal")
MOVEMENT_TYPES = (RECEIVED, ADJUSTMENT, WASTAGE, CORRECTION, USAGE, REVERSAL)
STAFF_MOVEMENT_TYPES = (RECEIVED, ADJUSTMENT, WASTAGE, CORRECTION)
MOVEMENT_LABELS = {RECEIVED: "Received", ADJUSTMENT: "Adjustment", WASTAGE: "Wastage", CORRECTION: "Stock count",
                   USAGE: "Used by order", REVERSAL: "Reversal"}
REASON_REQUIRED = (ADJUSTMENT, WASTAGE, CORRECTION, REVERSAL)

AVAILABLE, SOLD_OUT = "available", "sold_out"
MENU_AVAILABILITY = (AVAILABLE, SOLD_OUT)
LEVEL_LOW, LEVEL_OUT = "low", "out"
_LEVEL_RANK = {None: 0, LEVEL_LOW: 1, LEVEL_OUT: 2}

DEDUCTED, RESTORED = "deducted", "restored"
MAX_RECIPE_INGREDIENTS = 30
MAX_ALERT_EMAILS_PER_RESTAURANT_PER_HOUR = 20
ALERT_EMAILED_ACTION = "inventory.stock_alert_emailed"


class InventoryError(Exception):
    """status_code 422 (bad input), 404 (not here) or 409 (conflict)."""

    def __init__(self, message: str, status_code: int = 422):
        super().__init__(message)
        self.status_code = status_code


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


# --- Units and quantities ----------------------------------------------------------

def parse_unit(value) -> str:
    unit = _ALIASES.get(str(value or "").strip().lower())
    if unit is None:
        raise InventoryError("Unit must be one of: kg, g, litre, ml, pieces.")
    return unit


def compatible(unit_a: str, unit_b: str) -> bool:
    return UNITS[unit_a][0] == UNITS[unit_b][0]


def to_micro(quantity, from_unit: str, item_unit: str, *, allow_zero=False, allow_negative=False) -> int:
    """Exact conversion of `quantity` (number or decimal string) in
    from_unit to millionths of item_unit. Never rounds."""
    if isinstance(quantity, bool):
        raise InventoryError("Quantity must be a number.")
    try:
        amount = Decimal(str(quantity).strip())
    except (InvalidOperation, ValueError):
        raise InventoryError("Quantity must be a number.")
    if not amount.is_finite():
        raise InventoryError("Quantity must be a number.")
    if amount < 0 and not allow_negative:
        raise InventoryError("Quantity can't be negative.")
    if amount == 0 and not allow_zero:
        raise InventoryError("Quantity must be more than zero.")
    if not compatible(from_unit, item_unit):
        raise InventoryError(f"{UNIT_LABELS[from_unit]} can't be converted to {UNIT_LABELS[item_unit]}.")
    scaled = amount * UNITS[from_unit][1] / UNITS[item_unit][1]
    if abs(scaled) > MAX_UNITS:
        raise InventoryError("That quantity is too large.")
    micro = scaled * MICRO
    if micro != micro.to_integral_value():
        raise InventoryError(f"That quantity is too precise for an item counted in {UNIT_LABELS[item_unit]}.")
    return int(micro)


def fmt(micro: Optional[int]) -> Optional[str]:
    """Millionths -> plain decimal string without trailing zeros ("2.5")."""
    if micro is None:
        return None
    text = format(Decimal(int(micro)) / MICRO, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def level_for(quantity_micro: int, min_threshold_micro: int) -> Optional[str]:
    if quantity_micro <= 0:
        return LEVEL_OUT
    if quantity_micro <= min_threshold_micro:
        return LEVEL_LOW
    return None


def _clean(value, limit) -> Optional[str]:
    text = " ".join(str(value or "").split())[:limit]
    return text or None


# --- Inventory items ---------------------------------------------------------------

def item_or_404(db: Session, restaurant_id: int, item_id: int) -> models.InventoryItem:
    item = db.query(models.InventoryItem).filter_by(id=item_id, restaurant_id=restaurant_id).first()
    if item is None:
        raise InventoryError("Inventory item not found.", 404)
    return item


def _thresholds(unit, minimum, maximum) -> Tuple[int, Optional[int]]:
    min_micro = to_micro(minimum if minimum not in (None, "") else 0, unit, unit, allow_zero=True)
    max_micro = None if maximum in (None, "") else to_micro(maximum, unit, unit, allow_zero=True)
    if max_micro is not None and max_micro < min_micro:
        raise InventoryError("The maximum level can't be below the minimum level.")
    return min_micro, max_micro


def _cost(value) -> Optional[float]:
    if value in (None, ""):
        return None
    try:
        cost = Decimal(str(value))
    except InvalidOperation:
        raise InventoryError("Cost per unit must be a number.")
    if not cost.is_finite() or cost < 0 or cost > 100000:
        raise InventoryError("Cost per unit must be between 0 and 100,000.")
    return float(round(cost, 4))


def create_item(db: Session, restaurant_id: int, data: dict, actor) -> Tuple[models.InventoryItem, list]:
    name = _clean(data.get("name"), 200)
    category = _clean(data.get("category"), 100)
    if not name or not category:
        raise InventoryError("Name and category are required.")
    unit = parse_unit(data.get("unit"))
    min_micro, max_micro = _thresholds(unit, data.get("min_threshold"), data.get("max_threshold"))
    item = models.InventoryItem(
        restaurant_id=restaurant_id, name=name, category=category, sku=_clean(data.get("sku"), 64), unit=unit,
        quantity_micro=0, min_threshold_micro=min_micro, max_threshold_micro=max_micro,
        cost_per_unit=_cost(data.get("cost_per_unit")), supplier_name=_clean(data.get("supplier_name"), 200),
        supplier_contact=_clean(data.get("supplier_contact"), 320), is_active=True,
        created_at=_now(), updated_at=_now(),
    )
    db.add(item)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise InventoryError("Another inventory item already uses that SKU.", 409)
    opening = data.get("opening_quantity")
    if opening not in (None, "", 0, "0"):
        record_movement(db, restaurant_id, item.id, CORRECTION, opening, unit,
                        "Opening stock count", actor, expected_version=item.version, commit=False)
    else:
        _refresh_alert(db, item.id)
    # Receptionist Task 17: setting an item up is not a stock event -- the
    # person creating it knows its level -- so no alert email is sent (a new
    # item with nothing in stock used to email "OUT OF STOCK" at once). The
    # level is still recorded, so the next alert needs a real restock first.
    db.commit()
    db.refresh(item)
    return item, []


def update_item(db: Session, restaurant_id: int, item_id: int, data: dict, expected_version: int) -> models.InventoryItem:
    """Edits details only — never the stock quantity (that is a movement)."""
    item = item_or_404(db, restaurant_id, item_id)
    values = {}
    if "name" in data:
        values["name"] = _clean(data["name"], 200) or _raise("Name is required.")
    if "category" in data:
        values["category"] = _clean(data["category"], 100) or _raise("Category is required.")
    if "sku" in data:
        values["sku"] = _clean(data["sku"], 64)
    if "unit" in data and parse_unit(data["unit"]) != item.unit:
        raise InventoryError("An item's unit can't be changed once created; create a new item instead.")
    if "min_threshold" in data or "max_threshold" in data:
        minimum = data["min_threshold"] if "min_threshold" in data else fmt(item.min_threshold_micro)
        maximum = data["max_threshold"] if "max_threshold" in data else fmt(item.max_threshold_micro)
        values["min_threshold_micro"], values["max_threshold_micro"] = _thresholds(item.unit, minimum, maximum)
    if "cost_per_unit" in data:
        values["cost_per_unit"] = _cost(data["cost_per_unit"])
    for key, limit in (("supplier_name", 200), ("supplier_contact", 320)):
        if key in data:
            values[key] = _clean(data[key], limit)
    if "is_active" in data:
        values["is_active"] = bool(data["is_active"])
    values.update(version=models.InventoryItem.version + 1, updated_at=_now())
    try:
        result = db.execute(
            update(models.InventoryItem)
            .where(models.InventoryItem.id == item_id, models.InventoryItem.restaurant_id == restaurant_id,
                   models.InventoryItem.version == expected_version)
            .values(**values).execution_options(synchronize_session=False))
    except IntegrityError:
        db.rollback()
        raise InventoryError("Another inventory item already uses that SKU.", 409)
    if result.rowcount != 1:
        db.rollback()
        raise InventoryError("This item was changed by someone else. Review the latest details and try again.", 409)
    alerts = _refresh_alert(db, item_id)          # a threshold change can make an item low (or fine)
    db.commit()
    db.expire_all()
    item = item_or_404(db, restaurant_id, item_id)
    item._stock_alerts = alerts
    return item


def _raise(message):
    raise InventoryError(message)


# --- Stock movements -----------------------------------------------------------------

def _apply_delta(db: Session, item: models.InventoryItem, delta: int, *, allow_negative: bool,
                 expected_version: Optional[int] = None, set_to: Optional[int] = None) -> int:
    """One atomic stock change; returns the new balance or raises 409."""
    conditions = [models.InventoryItem.id == item.id, models.InventoryItem.restaurant_id == item.restaurant_id]
    if expected_version is not None:
        conditions.append(models.InventoryItem.version == expected_version)
    if set_to is None and not allow_negative and delta < 0:
        conditions.append(models.InventoryItem.quantity_micro + delta >= 0)
    new_value = set_to if set_to is not None else models.InventoryItem.quantity_micro + delta
    row = db.execute(
        update(models.InventoryItem).where(*conditions)
        .values(quantity_micro=new_value, version=models.InventoryItem.version + 1, updated_at=_now())
        .returning(models.InventoryItem.quantity_micro)
        .execution_options(synchronize_session=False)
    ).first()
    if row is None:
        db.rollback()
        db.expire_all()
        current = db.get(models.InventoryItem, item.id)
        if expected_version is not None and current is not None and current.version != expected_version:
            raise InventoryError("The stock of this item changed while you were entering this. "
                                 "Check the latest quantity and try again.", 409)
        have = fmt(current.quantity_micro if current else 0)
        raise InventoryError(f"Only {have} {UNIT_LABELS[item.unit]} of {item.name} recorded in stock; "
                             f"that would take it below zero. Use a stock count if the recorded amount is wrong.",
                             409)
    return int(row[0])


def record_movement(db: Session, restaurant_id: int, item_id: int, movement_type: str, quantity, unit,
                    reason, actor, *, purchase_reference=None, expected_version: Optional[int] = None,
                    commit: bool = True) -> Tuple[models.StockMovement, list]:
    """A staff stock movement. Returns (movement, alerts to email)."""
    if movement_type not in STAFF_MOVEMENT_TYPES:
        raise InventoryError("Movement type must be received, wastage, adjustment or a stock count.")
    item = item_or_404(db, restaurant_id, item_id)
    if not item.is_active:
        raise InventoryError("This item is inactive. Reactivate it before recording stock.", 409)
    entered_unit = parse_unit(unit or item.unit)
    reason = _clean(reason, 500)
    if movement_type in REASON_REQUIRED and not reason:
        raise InventoryError("Please give a reason.")
    if movement_type == CORRECTION:
        if expected_version is None:
            raise InventoryError("A stock count needs the item version you saw.")
        counted = to_micro(quantity, entered_unit, item.unit, allow_zero=True)
        if item.version != expected_version:
            raise InventoryError("The stock of this item changed while you were entering this. "
                                 "Check the latest quantity and try again.", 409)
        delta = counted - item.quantity_micro
        balance = _apply_delta(db, item, delta, allow_negative=True, expected_version=expected_version,
                               set_to=counted)
    else:
        amount = to_micro(quantity, entered_unit, item.unit, allow_negative=movement_type == ADJUSTMENT)
        if amount == 0:
            raise InventoryError("Quantity must not be zero.")
        delta = -amount if movement_type == WASTAGE else amount
        balance = _apply_delta(db, item, delta, allow_negative=False, expected_version=expected_version)
    movement = models.StockMovement(
        restaurant_id=restaurant_id, inventory_item_id=item_id, movement_type=movement_type,
        quantity_delta_micro=delta, entered_quantity=_clean(quantity, 40) or "0", entered_unit=entered_unit,
        balance_after_micro=balance, reason=reason,
        purchase_reference=_clean(purchase_reference, 100) if movement_type == RECEIVED else None,
        actor_type=getattr(actor, "auth_method", None) or "admin",
        actor_admin_user_id=getattr(actor, "admin_user_id", None), created_at=_now(),
    )
    db.add(movement)
    db.flush()
    alerts = _refresh_alert(db, item_id)
    if commit:
        db.commit()
        db.refresh(movement)
    return movement, alerts


def reverse_movement(db: Session, restaurant_id: int, movement_id: int, reason, actor) -> Tuple[models.StockMovement, list]:
    original = db.query(models.StockMovement).filter_by(id=movement_id, restaurant_id=restaurant_id).first()
    if original is None:
        raise InventoryError("Stock movement not found.", 404)
    reason = _clean(reason, 500)
    if not reason:
        raise InventoryError("Please give a reason.")
    if original.movement_type == REVERSAL:
        raise InventoryError("A reversal can't itself be reversed; record a new movement instead.", 409)
    if db.query(models.StockMovement.id).filter_by(reverses_movement_id=movement_id).first():
        raise InventoryError("This movement has already been reversed.", 409)
    item = db.get(models.InventoryItem, original.inventory_item_id)
    if original.movement_type == CORRECTION:
        later = (db.query(models.StockMovement.id)
                 .filter(models.StockMovement.inventory_item_id == item.id, models.StockMovement.id > original.id)
                 .first())
        if later:
            raise InventoryError("A stock count can only be reversed while it is the latest movement for "
                                 "the item. Do a new stock count instead.", 409)
    movement, alerts = _reversal(db, item, original, reason, actor)
    db.commit()
    db.refresh(movement)
    return movement, alerts


def _reversal(db, item, original, reason, actor):
    delta = -original.quantity_delta_micro
    balance = _apply_delta(db, item, delta, allow_negative=original.movement_type == USAGE)
    movement = models.StockMovement(
        restaurant_id=item.restaurant_id, inventory_item_id=item.id, movement_type=REVERSAL,
        quantity_delta_micro=delta, entered_quantity=fmt(abs(delta)), entered_unit=item.unit,
        balance_after_micro=balance, reason=reason, order_id=original.order_id,
        reverses_movement_id=original.id, actor_type=getattr(actor, "auth_method", None) or "system",
        actor_admin_user_id=getattr(actor, "admin_user_id", None), created_at=_now(),
    )
    db.add(movement)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise InventoryError("This movement has already been reversed.", 409)
    return movement, _refresh_alert(db, item.id)


# --- Low-stock alert levels ------------------------------------------------------------

def _refresh_alert(db: Session, item_id: int) -> list:
    """Brings alert_level in line with the stock; returns [(item_id, level)]
    when staff should be emailed (the level got worse). Atomic, so two
    simultaneous movements alert once."""
    row = db.query(models.InventoryItem.quantity_micro, models.InventoryItem.min_threshold_micro,
                   models.InventoryItem.alert_level, models.InventoryItem.is_active) \
        .filter(models.InventoryItem.id == item_id).first()
    if row is None:
        return []
    quantity, minimum, alerted, active = row
    level = level_for(quantity, minimum) if active else None
    if level == alerted:
        return []
    current = (models.InventoryItem.alert_level.is_(None) if alerted is None
               else models.InventoryItem.alert_level == alerted)
    result = db.execute(update(models.InventoryItem).where(models.InventoryItem.id == item_id, current)
                        .values(alert_level=level).execution_options(synchronize_session=False))
    if result.rowcount == 1 and _LEVEL_RANK[level] > _LEVEL_RANK[alerted]:
        return [(item_id, level)]
    return []


def alert_email(restaurant_name: str, item: models.InventoryItem, level: str) -> Tuple[str, str]:
    unit = UNIT_LABELS[item.unit]
    state = "is OUT OF STOCK" if level == LEVEL_OUT else "is running low"
    subject = f"Stock alert: {item.name} {state.replace('is ', '').lower()} — {restaurant_name}"
    lines = [f"{item.name} {state} at {restaurant_name}.", "",
             f"  Recorded stock: {fmt(item.quantity_micro)} {unit}",
             f"  Minimum level:  {fmt(item.min_threshold_micro)} {unit}"]
    if item.supplier_name:
        lines.append(f"  Supplier:       {item.supplier_name}")
    lines += ["", "Nothing has been ordered — Jantar AI does not place purchase orders.",
              "You won't get another email for this item until it has been restocked above its minimum level,",
              "unless it runs out completely.", "",
              f"Inventory: {config.FRONTEND_BASE_URL.rstrip('/')}/admin.html", ""]
    return subject, "\n".join(lines)


def send_stock_alert_task(item_id: int, level: str) -> None:
    """Background: email inventory managers about one low / out item.
    Never raises. Skipped if the item has recovered meanwhile."""
    db = SessionLocal()
    try:
        item = db.get(models.InventoryItem, item_id)
        if item is None or not item.is_active or item.alert_level != level:
            return
        if not config.RESEND_API_KEY or not config.EMAIL_FROM:
            logger.info("Stock alert not emailed: email not configured (item_id=%s)", item_id)
            return
        since = _now() - timedelta(hours=1)
        sent = db.query(func.count(models.AuditEvent.id)).filter(
            models.AuditEvent.action == ALERT_EMAILED_ACTION, models.AuditEvent.restaurant_id == item.restaurant_id,
            models.AuditEvent.created_at >= since).scalar()
        if sent >= MAX_ALERT_EMAILS_PER_RESTAURANT_PER_HOUR:
            logger.warning("Stock alert not emailed: hourly cap reached (restaurant_id=%s)", item.restaurant_id)
            return
        from .staff_handoff import verified_staff_recipients
        recipients = verified_staff_recipients(db, item.restaurant_id, permission=INVENTORY_MANAGE)
        restaurant = db.get(models.Restaurant, item.restaurant_id)
        subject, text = alert_email(restaurant.name, item, level)
        delivered = 0
        started = sbn._monotonic()
        for to in recipients:
            if sbn._send_with_retry(to_email=to, subject=subject, text=text,
                                    log_label=f"inventory_alert item_id={item.id}",
                                    idempotency_key=f"inventory-alert-{item.id}-{level}-{item.version}-{to}",
                                    started_at=started):
                delivered += 1
        record_audit_event(db, ALERT_EMAILED_ACTION, actor_type="system", restaurant_id=item.restaurant_id,
                           details={"inventory_item_id": item.id, "level": level, "recipients": len(recipients),
                                    "delivered": delivered})
        db.commit()
    except Exception:
        logger.exception("Stock alert task failed (item_id=%s)", item_id)
        db.rollback()
    finally:
        db.close()


def schedule_alerts(background_tasks, alerts: Iterable) -> None:
    for item_id, level in alerts or ():
        background_tasks.add_task(send_stock_alert_task, item_id, level)


# --- Recipes ---------------------------------------------------------------------------

def set_recipe(db: Session, restaurant_id: int, menu_item_id: int, ingredients: list) -> List[models.RecipeIngredient]:
    """Replaces a menu item's recipe (an empty list removes it). Affects
    future orders only."""
    menu_item = db.query(models.MenuItem).filter_by(id=menu_item_id, restaurant_id=restaurant_id).first()
    if menu_item is None:
        raise InventoryError("Menu item not found.", 404)
    if len(ingredients) > MAX_RECIPE_INGREDIENTS:
        raise InventoryError(f"A recipe can have at most {MAX_RECIPE_INGREDIENTS} ingredients.")
    rows, seen = [], set()
    for line in ingredients:
        item_id = int(line["inventory_item_id"])
        if item_id in seen:
            raise InventoryError("Each ingredient can appear only once in a recipe.")
        seen.add(item_id)
        item = item_or_404(db, restaurant_id, item_id)
        unit = parse_unit(line.get("unit") or item.unit)
        micro = to_micro(line.get("quantity"), unit, item.unit)
        rows.append(models.RecipeIngredient(
            restaurant_id=restaurant_id, menu_item_id=menu_item_id, inventory_item_id=item_id, quantity_micro=micro,
            entered_quantity=_clean(line.get("quantity"), 40), entered_unit=unit, created_at=_now(), updated_at=_now()))
    db.query(models.RecipeIngredient).filter_by(menu_item_id=menu_item_id, restaurant_id=restaurant_id) \
        .delete(synchronize_session=False)
    db.add_all(rows)
    db.commit()
    return recipe_for(db, restaurant_id, menu_item_id)


def recipe_for(db: Session, restaurant_id: int, menu_item_id: int) -> List[models.RecipeIngredient]:
    return (db.query(models.RecipeIngredient)
            .filter_by(restaurant_id=restaurant_id, menu_item_id=menu_item_id)
            .order_by(models.RecipeIngredient.id).all())


# --- Menu availability -------------------------------------------------------------------

@dataclass
class Availability:
    status: str                  # available | sold_out | uncertain
    reason: Optional[str] = None
    portions: Optional[int] = None   # portions the recorded stock covers (recipe items only)


def menu_availability(db: Session, restaurant_id: int) -> dict:
    """menu_item_id -> Availability. sold_out = marked by staff; uncertain =
    not marked, but a recipe ingredient is recorded as out of stock (the AI
    must not promise it and it can't be ordered online)."""
    menu = db.query(models.MenuItem).filter_by(restaurant_id=restaurant_id).all()
    recipes = (db.query(models.RecipeIngredient, models.InventoryItem)
               .join(models.InventoryItem, models.InventoryItem.id == models.RecipeIngredient.inventory_item_id)
               .filter(models.RecipeIngredient.restaurant_id == restaurant_id).all())
    by_menu = {}
    for recipe, item in recipes:
        by_menu.setdefault(recipe.menu_item_id, []).append((recipe, item))
    out = {}
    for menu_item in menu:
        lines = [(r, i) for r, i in by_menu.get(menu_item.id, []) if i.is_active]
        portions = min((max(i.quantity_micro, 0) // r.quantity_micro for r, i in lines), default=None)
        if menu_item.availability == SOLD_OUT:
            out[menu_item.id] = Availability(SOLD_OUT, "Marked sold out by staff", portions)
        elif lines and portions == 0:
            missing = ", ".join(sorted(i.name for r, i in lines if i.quantity_micro < r.quantity_micro))
            out[menu_item.id] = Availability("uncertain", f"Not enough recorded stock of {missing}", 0)
        else:
            out[menu_item.id] = Availability(AVAILABLE, None, portions)
    return out


def set_menu_availability(db: Session, restaurant_id: int, menu_item_id: int, availability: str) -> models.MenuItem:
    if availability not in MENU_AVAILABILITY:
        raise InventoryError("Availability must be available or sold_out.")
    menu_item = db.query(models.MenuItem).filter_by(id=menu_item_id, restaurant_id=restaurant_id).first()
    if menu_item is None:
        raise InventoryError("Menu item not found.", 404)
    menu_item.availability = availability
    db.commit()
    db.refresh(menu_item)
    return menu_item


# --- Order integration (called by app/orders.change_status) ---------------------------------

def on_order_status_change(db: Session, order_id: int, from_status: str, to_status: str,
                           actor_type: str, actor_admin_user_id: Optional[int]) -> list:
    """Runs inside the order status transaction (the caller commits).
    Returns alerts to email after the commit."""
    from . import orders
    if to_status == orders.ACCEPTED:
        return _deduct_for_order(db, order_id, actor_type, actor_admin_user_id)
    if to_status == orders.CANCELLED and from_status == orders.ACCEPTED:
        return _restore_for_order(db, order_id, actor_type, actor_admin_user_id)
    return []


def _deduct_for_order(db, order_id, actor_type, actor_admin_user_id) -> list:
    order = db.get(models.Order, order_id)
    totals, unmapped = {}, []
    for line in order.items:
        recipe = [] if line.menu_item_id is None else recipe_for(db, order.restaurant_id, line.menu_item_id)
        if not recipe:
            unmapped.append(line.name)
            continue
        for ingredient in recipe:
            totals[ingredient.inventory_item_id] = (totals.get(ingredient.inventory_item_id, 0)
                                                    + ingredient.quantity_micro * line.quantity)
    marker = models.OrderStockDeduction(order_id=order_id, restaurant_id=order.restaurant_id, status=DEDUCTED,
                                        unmapped_items=json.dumps(sorted(set(unmapped))) if unmapped else None,
                                        created_at=_now())
    if db.get(models.OrderStockDeduction, order_id) is not None:
        return []                                       # already deducted: never twice
    # The order's own atomic status change (orders.change_status) admits one
    # acceptance; the primary key on order_id is the last line of defence
    # (a duplicate fails the whole transaction rather than deducting twice).
    db.add(marker)
    db.flush()
    alerts = []
    for item_id, total in sorted(totals.items()):
        item = db.get(models.InventoryItem, item_id)
        # Inactive items are no longer tracked (they are hidden from stock
        # lists, alerts and menu availability), so they aren't deducted either
        # (Receptionist Task 17 -- previously they were, invisibly).
        if item is None or item.restaurant_id != order.restaurant_id or not item.is_active:
            continue
        balance = _apply_delta(db, item, -total, allow_negative=True)
        db.add(models.StockMovement(
            restaurant_id=order.restaurant_id, inventory_item_id=item_id, movement_type=USAGE,
            quantity_delta_micro=-total, entered_quantity=fmt(total), entered_unit=item.unit,
            balance_after_micro=balance, reason=f"Order #{order_id} accepted", order_id=order_id,
            actor_type=actor_type, actor_admin_user_id=actor_admin_user_id, created_at=_now()))
        db.flush()
        alerts += _refresh_alert(db, item_id)
    logger.info("Order stock deducted (order_id=%s ingredients=%s unmapped_lines=%s)",
                order_id, len(totals), len(unmapped))
    return alerts


def _restore_for_order(db, order_id, actor_type, actor_admin_user_id) -> list:
    result = db.execute(update(models.OrderStockDeduction)
                        .where(models.OrderStockDeduction.order_id == order_id,
                               models.OrderStockDeduction.status == DEDUCTED)
                        .values(status=RESTORED, restored_at=_now()).execution_options(synchronize_session=False))
    if result.rowcount != 1:
        return []
    alerts = []
    usages = db.query(models.StockMovement).filter_by(order_id=order_id, movement_type=USAGE).all()
    actor = _SystemActor(actor_type, actor_admin_user_id)
    for usage in usages:
        if db.query(models.StockMovement.id).filter_by(reverses_movement_id=usage.id).first():
            continue                                    # already reversed by hand
        item = db.get(models.InventoryItem, usage.inventory_item_id)
        _, more = _reversal(db, item, usage, f"Order #{order_id} cancelled before cooking", actor)
        alerts += more
    return alerts


@dataclass
class _SystemActor:
    auth_method: str
    admin_user_id: Optional[int]


def order_stock_summary(db: Session, restaurant_id: int, order_id: int) -> Optional[dict]:
    row = db.query(models.OrderStockDeduction).filter_by(order_id=order_id, restaurant_id=restaurant_id).first()
    if row is None:
        return None
    return {"status": row.status, "unmapped_items": json.loads(row.unmapped_items) if row.unmapped_items else []}
