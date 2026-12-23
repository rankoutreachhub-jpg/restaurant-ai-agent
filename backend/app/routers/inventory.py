"""
Inventory API (Receptionist Task 14; rules in app/inventory.py).

Restaurant-scoped like every admin resource: get_current_admin +
require_restaurant_access first, another restaurant's rows are a 404, and
writes need the session's CSRF token (enforced for every unsafe admin
request). Permissions:

  inventory.view    read items, movements, recipes, availability; ask the
                    read-only assistant           (owner, manager, kitchen
                                                   staff, accountant; platform
                                                   support read-only)
  inventory.stock   record received / wastage / adjustment / stock count,
                    reverse a movement, mark menu items sold out
                                                  (owner, manager, kitchen staff)
  inventory.manage  create and edit items (thresholds, costs, suppliers)
                    and recipes                   (owner, manager)

Every change is audit-logged (ids, types and amounts; never free text).
Low-stock emails are sent in the background after the change is saved.
"""

from datetime import datetime, timedelta, timezone
from typing import List, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from .. import inventory, inventory_assistant, models, schemas
from ..audit import record_audit_event
from ..auth import AdminIdentity, get_current_admin
from ..authz import require_restaurant_access
from ..database import get_db
from ..rate_limit import admin_rate_limiter
from ..roles import INVENTORY_MANAGE, INVENTORY_STOCK, INVENTORY_VIEW

router = APIRouter(prefix="/admin", tags=["Admin - Inventory"], dependencies=[Depends(admin_rate_limiter)])
BASE = "/restaurant/{restaurant_id}/inventory"


def _error(error: inventory.InventoryError):
    if error.status_code == 404:
        raise HTTPException(status_code=404, detail=str(error))
    return JSONResponse(status_code=error.status_code, content={"detail": str(error)})


def _item_out(item: models.InventoryItem) -> schemas.InventoryItemOut:
    return schemas.InventoryItemOut(
        id=item.id, name=item.name, category=item.category, sku=item.sku, unit=item.unit,
        unit_label=inventory.UNIT_LABELS[item.unit], quantity=inventory.fmt(item.quantity_micro),
        min_threshold=inventory.fmt(item.min_threshold_micro), max_threshold=inventory.fmt(item.max_threshold_micro),
        cost_per_unit=item.cost_per_unit, supplier_name=item.supplier_name, supplier_contact=item.supplier_contact,
        is_active=item.is_active,
        level=inventory.level_for(item.quantity_micro, item.min_threshold_micro) if item.is_active else None,
        version=item.version, created_at=item.created_at, updated_at=item.updated_at)


def _labels(db: Session, ids) -> dict:
    ids = {i for i in ids if i}
    if not ids:
        return {}
    return {u.id: (u.label or u.email or f"Staff #{u.id}")
            for u in db.query(models.AdminUser).filter(models.AdminUser.id.in_(ids)).all()}


def _movements_out(db: Session, rows) -> List[schemas.StockMovementOut]:
    labels = _labels(db, [m.actor_admin_user_id for m, _ in rows])
    ids = [m.id for m, _ in rows]
    reversed_by = dict(db.query(models.StockMovement.reverses_movement_id, models.StockMovement.id)
                       .filter(models.StockMovement.reverses_movement_id.in_(ids)).all()) if ids else {}
    out = []
    for m, item in rows:
        delta = m.quantity_delta_micro
        actor = labels.get(m.actor_admin_user_id) or ("System" if m.actor_type == "system" else
                                                      "Platform admin (API key)" if m.actor_type == "api_key"
                                                      else "Staff")
        out.append(schemas.StockMovementOut(
            id=m.id, inventory_item_id=item.id, item_name=item.name, unit_label=inventory.UNIT_LABELS[item.unit],
            movement_type=m.movement_type, movement_label=inventory.MOVEMENT_LABELS[m.movement_type],
            change=("+" if delta >= 0 else "-") + inventory.fmt(abs(delta)), entered_quantity=m.entered_quantity,
            entered_unit=m.entered_unit, balance_after=inventory.fmt(m.balance_after_micro), reason=m.reason,
            order_id=m.order_id, purchase_reference=m.purchase_reference,
            reverses_movement_id=m.reverses_movement_id, reversed_by_movement_id=reversed_by.get(m.id),
            actor_label=actor, created_at=m.created_at))
    return out


# --- Overview and items ----------------------------------------------------------------

@router.get(BASE + "/summary", response_model=schemas.InventorySummaryOut)
def summary(restaurant_id: int, db: Session = Depends(get_db),
            current_admin: AdminIdentity = Depends(get_current_admin)):
    require_restaurant_access(restaurant_id, db, current_admin, permission=INVENTORY_VIEW)
    items = db.query(models.InventoryItem).filter_by(restaurant_id=restaurant_id, is_active=True).all()
    levels = [inventory.level_for(i.quantity_micro, i.min_threshold_micro) for i in items]
    return schemas.InventorySummaryOut(
        active_items=len(items), low=levels.count(inventory.LEVEL_LOW), out=levels.count(inventory.LEVEL_OUT),
        can_view=True, can_record_stock=current_admin.has_permission(restaurant_id, INVENTORY_STOCK),
        can_manage=current_admin.has_permission(restaurant_id, INVENTORY_MANAGE))


@router.get(BASE + "/items", response_model=List[schemas.InventoryItemOut])
def list_items(
    restaurant_id: int,
    level: Optional[str] = Query(default=None, pattern="^(low|out|attention|ok)$"),
    q: Optional[str] = Query(default=None, max_length=100),
    category: Optional[str] = Query(default=None, max_length=100),
    include_inactive: bool = False,
    db: Session = Depends(get_db),
    current_admin: AdminIdentity = Depends(get_current_admin),
):
    require_restaurant_access(restaurant_id, db, current_admin, permission=INVENTORY_VIEW)
    query = db.query(models.InventoryItem).filter(models.InventoryItem.restaurant_id == restaurant_id)
    if not include_inactive:
        query = query.filter(models.InventoryItem.is_active.is_(True))
    if category:
        query = query.filter(models.InventoryItem.category == category)
    items = query.order_by(models.InventoryItem.category, models.InventoryItem.name, models.InventoryItem.id).all()
    if q and q.strip():
        needle = q.strip().lower()
        items = [i for i in items if needle in i.name.lower() or needle in (i.sku or "").lower()
                 or needle in (i.supplier_name or "").lower()]
    out = [_item_out(i) for i in items]
    if level == "attention":
        out = [i for i in out if i.level]
    elif level == "ok":
        out = [i for i in out if not i.level]
    elif level:
        out = [i for i in out if i.level == level]
    return out


@router.post(BASE + "/items", response_model=schemas.InventoryItemOut, status_code=201)
def create_item(restaurant_id: int, body: schemas.InventoryItemCreate, background_tasks: BackgroundTasks,
                db: Session = Depends(get_db), current_admin: AdminIdentity = Depends(get_current_admin)):
    require_restaurant_access(restaurant_id, db, current_admin, permission=INVENTORY_MANAGE)
    try:
        item, alerts = inventory.create_item(db, restaurant_id, body.model_dump(), current_admin)
    except inventory.InventoryError as error:
        return _error(error)
    record_audit_event(db, "inventory.item_created", actor=current_admin, restaurant_id=restaurant_id,
                       details={"inventory_item_id": item.id, "unit": item.unit})
    db.commit()
    inventory.schedule_alerts(background_tasks, alerts)
    return _item_out(item)


@router.patch(BASE + "/items/{item_id}", response_model=schemas.InventoryItemOut)
def update_item(restaurant_id: int, item_id: int, body: schemas.InventoryItemUpdate,
                background_tasks: BackgroundTasks, db: Session = Depends(get_db),
                current_admin: AdminIdentity = Depends(get_current_admin)):
    require_restaurant_access(restaurant_id, db, current_admin, permission=INVENTORY_MANAGE)
    data = body.model_dump(exclude_unset=True)
    expected = data.pop("expected_version")
    try:
        item = inventory.update_item(db, restaurant_id, item_id, data, expected)
    except inventory.InventoryError as error:
        return _error(error)
    record_audit_event(db, "inventory.item_updated", actor=current_admin, restaurant_id=restaurant_id,
                       details={"inventory_item_id": item_id, "fields": sorted(data)})
    db.commit()
    inventory.schedule_alerts(background_tasks, getattr(item, "_stock_alerts", []))
    return _item_out(item)


# --- Stock movements ------------------------------------------------------------------------

@router.get(BASE + "/movements", response_model=List[schemas.StockMovementOut])
def list_movements(
    restaurant_id: int,
    item_id: Optional[int] = None,
    movement_type: Optional[str] = Query(default=None, max_length=20),
    days: int = Query(default=30, ge=1, le=365),
    limit: int = Query(default=200, ge=1, le=500),
    db: Session = Depends(get_db),
    current_admin: AdminIdentity = Depends(get_current_admin),
):
    require_restaurant_access(restaurant_id, db, current_admin, permission=INVENTORY_VIEW)
    if movement_type and movement_type not in inventory.MOVEMENT_TYPES:
        raise HTTPException(status_code=422, detail="Unknown movement type.")
    since = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=days)
    query = (db.query(models.StockMovement, models.InventoryItem)
             .join(models.InventoryItem, models.InventoryItem.id == models.StockMovement.inventory_item_id)
             .filter(models.StockMovement.restaurant_id == restaurant_id, models.StockMovement.created_at >= since))
    if item_id is not None:
        query = query.filter(models.StockMovement.inventory_item_id == item_id)
    if movement_type:
        query = query.filter(models.StockMovement.movement_type == movement_type)
    return _movements_out(db, query.order_by(models.StockMovement.id.desc()).limit(limit).all())


@router.post(BASE + "/items/{item_id}/movements", response_model=schemas.StockMovementOut, status_code=201)
def record_movement(restaurant_id: int, item_id: int, body: schemas.StockMovementIn,
                    background_tasks: BackgroundTasks, db: Session = Depends(get_db),
                    current_admin: AdminIdentity = Depends(get_current_admin)):
    require_restaurant_access(restaurant_id, db, current_admin, permission=INVENTORY_STOCK)
    try:
        movement, alerts = inventory.record_movement(
            db, restaurant_id, item_id, body.movement_type, body.quantity, body.unit, body.reason, current_admin,
            purchase_reference=body.purchase_reference, expected_version=body.expected_version)
    except inventory.InventoryError as error:
        return _error(error)
    record_audit_event(db, "inventory.movement_recorded", actor=current_admin, restaurant_id=restaurant_id,
                       details={"movement_id": movement.id, "inventory_item_id": item_id,
                                "movement_type": movement.movement_type,
                                "change_micro": movement.quantity_delta_micro,
                                "via": "assistant_proposal" if body.from_assistant else "form"})
    db.commit()
    inventory.schedule_alerts(background_tasks, alerts)
    item = db.get(models.InventoryItem, item_id)
    return _movements_out(db, [(movement, item)])[0]


@router.post(BASE + "/movements/{movement_id}/reverse", response_model=schemas.StockMovementOut, status_code=201)
def reverse_movement(restaurant_id: int, movement_id: int, body: schemas.StockReversalIn,
                     background_tasks: BackgroundTasks, db: Session = Depends(get_db),
                     current_admin: AdminIdentity = Depends(get_current_admin)):
    require_restaurant_access(restaurant_id, db, current_admin, permission=INVENTORY_STOCK)
    try:
        movement, alerts = inventory.reverse_movement(db, restaurant_id, movement_id, body.reason, current_admin)
    except inventory.InventoryError as error:
        return _error(error)
    record_audit_event(db, "inventory.movement_reversed", actor=current_admin, restaurant_id=restaurant_id,
                       details={"movement_id": movement.id, "reverses_movement_id": movement_id,
                                "inventory_item_id": movement.inventory_item_id})
    db.commit()
    inventory.schedule_alerts(background_tasks, alerts)
    item = db.get(models.InventoryItem, movement.inventory_item_id)
    return _movements_out(db, [(movement, item)])[0]


# --- Menu: recipes and availability ------------------------------------------------------------

def _menu_out(db: Session, restaurant_id: int, menu_item_ids=None) -> List[schemas.MenuStockOut]:
    menu = db.query(models.MenuItem).filter_by(restaurant_id=restaurant_id)
    if menu_item_ids is not None:
        menu = menu.filter(models.MenuItem.id.in_(menu_item_ids))
    menu = menu.order_by(models.MenuItem.category, models.MenuItem.name, models.MenuItem.id).all()
    state = inventory.menu_availability(db, restaurant_id)
    lines = (db.query(models.RecipeIngredient, models.InventoryItem)
             .join(models.InventoryItem, models.InventoryItem.id == models.RecipeIngredient.inventory_item_id)
             .filter(models.RecipeIngredient.restaurant_id == restaurant_id)
             .order_by(models.RecipeIngredient.id).all())
    recipes = {}
    for line, item in lines:
        recipes.setdefault(line.menu_item_id, []).append(schemas.RecipeLineOut(
            inventory_item_id=item.id, item_name=item.name, quantity=line.entered_quantity, unit=line.entered_unit,
            per_portion_in_item_unit=inventory.fmt(line.quantity_micro), item_unit=inventory.UNIT_LABELS[item.unit]))
    out = []
    for m in menu:
        s = state[m.id]
        out.append(schemas.MenuStockOut(
            menu_item_id=m.id, name=m.name, category=m.category, availability=m.availability, effective=s.status,
            reason=s.reason, portions_in_stock=s.portions if m.id in recipes else None,
            recipe=recipes.get(m.id, [])))
    return out


@router.get(BASE + "/menu", response_model=List[schemas.MenuStockOut])
def menu_stock(restaurant_id: int, db: Session = Depends(get_db),
               current_admin: AdminIdentity = Depends(get_current_admin)):
    require_restaurant_access(restaurant_id, db, current_admin, permission=INVENTORY_VIEW)
    return _menu_out(db, restaurant_id)


@router.put(BASE + "/menu/{menu_item_id}/recipe", response_model=schemas.MenuStockOut)
def set_recipe(restaurant_id: int, menu_item_id: int, body: schemas.RecipeIn, db: Session = Depends(get_db),
               current_admin: AdminIdentity = Depends(get_current_admin)):
    require_restaurant_access(restaurant_id, db, current_admin, permission=INVENTORY_MANAGE)
    try:
        inventory.set_recipe(db, restaurant_id, menu_item_id, [line.model_dump() for line in body.ingredients])
    except inventory.InventoryError as error:
        return _error(error)
    record_audit_event(db, "inventory.recipe_updated", actor=current_admin, restaurant_id=restaurant_id,
                       details={"menu_item_id": menu_item_id, "ingredients": len(body.ingredients)})
    db.commit()
    return _menu_out(db, restaurant_id, [menu_item_id])[0]


@router.post(BASE + "/menu/{menu_item_id}/availability", response_model=schemas.MenuStockOut)
def set_availability(restaurant_id: int, menu_item_id: int, body: schemas.MenuAvailabilityIn,
                     db: Session = Depends(get_db), current_admin: AdminIdentity = Depends(get_current_admin)):
    require_restaurant_access(restaurant_id, db, current_admin, permission=INVENTORY_STOCK)
    try:
        inventory.set_menu_availability(db, restaurant_id, menu_item_id, body.availability)
    except inventory.InventoryError as error:
        return _error(error)
    record_audit_event(db, "inventory.availability_changed", actor=current_admin, restaurant_id=restaurant_id,
                       details={"menu_item_id": menu_item_id, "availability": body.availability})
    db.commit()
    return _menu_out(db, restaurant_id, [menu_item_id])[0]


@router.get(BASE + "/order-deductions", response_model=List[schemas.OrderDeductionOut])
def order_deductions(restaurant_id: int, days: int = Query(default=7, ge=1, le=90), db: Session = Depends(get_db),
                     current_admin: AdminIdentity = Depends(get_current_admin)):
    require_restaurant_access(restaurant_id, db, current_admin, permission=INVENTORY_VIEW)
    since = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=days)
    rows = (db.query(models.OrderStockDeduction)
            .filter(models.OrderStockDeduction.restaurant_id == restaurant_id,
                    models.OrderStockDeduction.created_at >= since)
            .order_by(models.OrderStockDeduction.created_at.desc()).limit(200).all())
    return [schemas.OrderDeductionOut(order_id=r.order_id, status=r.status, created_at=r.created_at,
                                      restored_at=r.restored_at,
                                      unmapped_items=inventory.order_stock_summary(db, restaurant_id,
                                                                                   r.order_id)["unmapped_items"])
            for r in rows]


# --- AI inventory assistant ------------------------------------------------------------------------

@router.post(BASE + "/assistant", response_model=schemas.InventoryAssistantOut)
def assistant(restaurant_id: int, body: schemas.InventoryAssistantIn, db: Session = Depends(get_db),
              current_admin: AdminIdentity = Depends(get_current_admin)):
    restaurant = require_restaurant_access(restaurant_id, db, current_admin, permission=INVENTORY_VIEW)
    can_propose = current_admin.has_permission(restaurant_id, INVENTORY_STOCK)
    try:
        result = inventory_assistant.ask(db, restaurant, body.question, can_propose)
    except Exception:
        inventory_assistant.logger.exception("Inventory assistant failed (restaurant_id=%s)", restaurant_id)
        raise HTTPException(status_code=502, detail="The inventory assistant is unavailable right now. "
                                                    "Nothing was changed.")
    record_audit_event(db, "inventory.assistant_used", actor=current_admin, restaurant_id=restaurant_id,
                       details={"proposals": len(result["proposals"])})
    db.commit()
    return result
