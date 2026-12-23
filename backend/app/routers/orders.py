"""
Kitchen order board API (Receptionist Task 12; see app/orders.py).

Restaurant-scoped like every other admin resource: get_current_admin +
require_restaurant_access, with orders.view to read and orders.manage to
change status (owner, manager, front desk, kitchen staff, waiter; platform
support is read-only; accountants have neither). Another restaurant's order
is a 404. A status change names the status the member of staff saw
(expected_status); if someone else changed it first, or the step isn't
allowed, the answer is 409 with the order's current status, and nothing
changes. Every change is recorded (order history + audit log) and the
customer is told about meaningful changes (accepted, ready, cancelled)
afterwards, in the background.
"""

from datetime import datetime, timedelta, timezone
from typing import List, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session, selectinload

from .. import inventory, models, orders, schemas
from ..audit import record_audit_event
from ..auth import AdminIdentity, get_current_admin
from ..authz import require_restaurant_access
from ..database import get_db
from ..rate_limit import admin_rate_limiter
from ..roles import ORDERS_MANAGE, ORDERS_VIEW

router = APIRouter(prefix="/admin", tags=["Admin - Orders"], dependencies=[Depends(admin_rate_limiter)])

ACTIVE = (orders.NEW, orders.ACCEPTED, orders.PREPARING, orders.READY)


def _out(order: models.Order) -> schemas.OrderOut:
    out = schemas.OrderOut.model_validate(order)
    out.allowed_next = list(orders.TRANSITIONS.get(order.status, ()))
    return out


def _order_or_404(db: Session, restaurant_id: int, order_id: int) -> models.Order:
    order = (db.query(models.Order).options(selectinload(models.Order.items), selectinload(models.Order.events))
             .filter_by(id=order_id, restaurant_id=restaurant_id).first())
    if order is None:
        raise HTTPException(status_code=404, detail="Order not found")
    return order


@router.get("/restaurant/{restaurant_id}/orders", response_model=List[schemas.OrderOut])
def list_orders(
    restaurant_id: int,
    status: Optional[str] = Query(default=None, description="Comma-separated statuses; default: active orders."),
    finished_since_hours: int = Query(default=12, ge=1, le=168,
                                      description="Completed/cancelled orders from this many hours back."),
    limit: int = Query(default=200, ge=1, le=500),
    db: Session = Depends(get_db),
    current_admin: AdminIdentity = Depends(get_current_admin),
):
    require_restaurant_access(restaurant_id, db, current_admin, permission=ORDERS_VIEW)
    wanted = [s for s in (status.split(",") if status else ACTIVE) if s]
    if any(s not in orders.STATUSES for s in wanted):
        raise HTTPException(status_code=422, detail="Unknown order status.")
    query = (db.query(models.Order).options(selectinload(models.Order.items), selectinload(models.Order.events))
             .filter(models.Order.restaurant_id == restaurant_id, models.Order.status.in_(wanted)))
    if any(s in (orders.COMPLETED, orders.CANCELLED) for s in wanted):
        since = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=finished_since_hours)
        query = query.filter((models.Order.status.in_(ACTIVE)) | (models.Order.updated_at >= since))
    return [_out(o) for o in query.order_by(models.Order.created_at.asc(), models.Order.id.asc()).limit(limit)]


@router.get("/restaurant/{restaurant_id}/orders/{order_id}", response_model=schemas.OrderOut)
def get_order(restaurant_id: int, order_id: int, db: Session = Depends(get_db),
              current_admin: AdminIdentity = Depends(get_current_admin)):
    require_restaurant_access(restaurant_id, db, current_admin, permission=ORDERS_VIEW)
    return _out(_order_or_404(db, restaurant_id, order_id))


@router.post("/restaurant/{restaurant_id}/orders/{order_id}/status", response_model=schemas.OrderOut)
def change_order_status(
    restaurant_id: int,
    order_id: int,
    change: schemas.OrderStatusChange,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    current_admin: AdminIdentity = Depends(get_current_admin),
):
    require_restaurant_access(restaurant_id, db, current_admin, permission=ORDERS_MANAGE)
    _order_or_404(db, restaurant_id, order_id)
    try:
        event = orders.change_status(db, restaurant_id, order_id, change.to_status, change.expected_status,
                                     actor_type=current_admin.auth_method or "admin",
                                     actor_admin_user_id=current_admin.admin_user_id)
    except orders.TransitionError as error:
        return JSONResponse(status_code=409, content={"detail": str(error), "current_status": error.current_status})
    record_audit_event(db, "order.status_changed", actor=current_admin, restaurant_id=restaurant_id,
                       details={"order_id": order_id, "from_status": event.from_status, "to_status": event.to_status})
    db.commit()
    if event.to_status in orders.CUSTOMER_UPDATE_STATUSES:
        background_tasks.add_task(orders.notify_customer_task, event.id)
    inventory.schedule_alerts(background_tasks, getattr(event, "stock_alerts", []))  # Task 14
    db.expire_all()
    return _out(_order_or_404(db, restaurant_id, order_id))
