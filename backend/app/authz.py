"""
Restaurant-scoping enforcement (Stage 3 Step 3 — multi-tenant
authorization; Phase 1 adds role-based permissions).

app/auth.py answers "who is calling" (AdminIdentity). This module
answers "may that identity touch this particular restaurant_id, and do
this to it" — the one check every restaurant-scoped admin/booking route
must run before doing anything else, so it lives in exactly one place
rather than being reimplemented per handler.

The restaurant_id in a request path is only ever a LOOKUP key here, never
evidence of authorization: membership and role are resolved from the
caller's own server-side AdminRestaurantAccess rows (carried on
AdminIdentity), so a forged or guessed restaurant_id gets nowhere.

A superadmin may access every restaurant. A platform support admin may
read every restaurant but never write. A restaurant user may only access
restaurants explicitly granted via AdminRestaurantAccess, and only within
their role's permissions (app/roles.py).

Not a member (or the restaurant doesn't exist) → 404 "Restaurant not
found", deliberately identical in both cases: a 403 would confirm to a
caller that a given restaurant_id exists even though they can't touch it,
letting them enumerate other tenants' IDs.

A member whose role lacks the permission → 403. Membership is already
known to that caller, so a 403 reveals nothing new, and it gives the
dashboard an honest "your role can't do this" instead of a misleading 404.

`permission` is a REQUIRED keyword argument on purpose: no call site can
silently fall back to "any member may do anything".
"""

from fastapi import HTTPException
from sqlalchemy.orm import Session

from . import models
from .auth import AdminIdentity
from .roles import ALL_PERMISSIONS

_NOT_FOUND = HTTPException(status_code=404, detail="Restaurant not found")
_FORBIDDEN = HTTPException(status_code=403, detail="Your role does not permit this action for this restaurant.")


def require_restaurant_access(
    restaurant_id: int, db: Session, current_admin: AdminIdentity, *, permission: str
) -> models.Restaurant:
    """Returns the Restaurant row if it exists AND current_admin may
    access it AND holds `permission` there; otherwise raises 404/403 as
    described in the module docstring. Every restaurant-scoped route
    should call this as its first step."""
    if permission not in ALL_PERMISSIONS:
        raise ValueError(f"Unknown permission: {permission!r}")
    restaurant = (
        db.query(models.Restaurant).filter(models.Restaurant.id == restaurant_id).first()
    )
    if not restaurant or not current_admin.may_access(restaurant_id):
        raise _NOT_FOUND
    if not current_admin.has_permission(restaurant_id, permission):
        raise _FORBIDDEN
    return restaurant
