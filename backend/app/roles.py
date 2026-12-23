"""
Role-based access control foundation (Phase 1).

Two separate role families, never mixed:

  Restaurant roles — stored per (admin user, restaurant) grant on
  AdminRestaurantAccess.role, because the same person can hold different
  roles at different restaurants. Only the platform superadmin can assign
  them (app/routers/platform_admin.py); there is no endpoint through which
  a restaurant user can grant or change any role, including their own.

  Platform roles — stored on AdminUser.platform_role, honoured ONLY for a
  password-authenticated session (never for an API key), and settable
  only through the documented manual SQL procedure. The pre-existing
  ADMIN_API_KEY env-var superadmin is equivalent to "super_admin".

Permissions are checked server-side by app/authz.py:require_restaurant_access
on every restaurant-scoped route; nothing here relies on the frontend
hiding a button.

Phase 1 has no kitchen/POS/ordering features yet, so kitchen_staff and
waiter only hold view permissions today; later phases add permissions
for their own feature areas rather than repurposing these.
"""

from typing import Literal

OWNER = "owner"
MANAGER = "manager"
FRONT_DESK = "front_desk"
KITCHEN_STAFF = "kitchen_staff"
WAITER = "waiter"
ACCOUNTANT = "accountant"

RESTAURANT_ROLES = (OWNER, MANAGER, FRONT_DESK, KITCHEN_STAFF, WAITER, ACCOUNTANT)
RestaurantRole = Literal["owner", "manager", "front_desk", "kitchen_staff", "waiter", "accountant"]

SUPER_ADMIN = "super_admin"
SUPPORT_ADMIN = "support_admin"
PLATFORM_ROLES = (SUPER_ADMIN, SUPPORT_ADMIN)

RESTAURANT_VIEW = "restaurant.view"
RESTAURANT_MANAGE = "restaurant.manage"
BOOKINGS_VIEW = "bookings.view"
BOOKINGS_MANAGE = "bookings.manage"
CONVERSATIONS_VIEW = "conversations.view"
# Resolve an AI-receptionist staff handoff (Receptionist Task 4).
CONVERSATIONS_MANAGE = "conversations.manage"
# Kitchen order management (Receptionist Task 12): see orders, and move them
# through New -> Accepted -> Preparing -> Ready -> Completed / Cancelled.
ORDERS_VIEW = "orders.view"
ORDERS_MANAGE = "orders.manage"
# Customer support cases (Receptionist Task 13): read the support inbox, and
# assign / reply / add internal notes / change status. Customer-facing roles
# only — kitchen staff, waiters and accountants don't get them.
SUPPORT_VIEW = "support.view"
SUPPORT_MANAGE = "support.manage"
# Inventory (Receptionist Task 14): inventory.view reads stock, movements and
# recipes and uses the read-only inventory assistant; inventory.stock records
# stock movements (received, wastage, adjustment, count correction, reversal)
# and marks menu items available / sold out; inventory.manage creates and
# edits inventory items (thresholds, costs, suppliers) and recipes.
INVENTORY_VIEW = "inventory.view"
INVENTORY_STOCK = "inventory.stock"
INVENTORY_MANAGE = "inventory.manage"
# Manager overview (Receptionist Task 15): the cross-module operations
# dashboard and read-only AI manager assistant. Owners and managers only
# (platform support read-only); every other role keeps using its own tabs
# (orders, support, inventory), which show only what its work needs.
OPERATIONS_VIEW = "operations.view"
BILLING_VIEW = "billing.view"
BILLING_MANAGE = "billing.manage"

ALL_PERMISSIONS = frozenset({
    RESTAURANT_VIEW, RESTAURANT_MANAGE,
    BOOKINGS_VIEW, BOOKINGS_MANAGE,
    CONVERSATIONS_VIEW, CONVERSATIONS_MANAGE,
    ORDERS_VIEW, ORDERS_MANAGE,
    SUPPORT_VIEW, SUPPORT_MANAGE,
    INVENTORY_VIEW, INVENTORY_STOCK, INVENTORY_MANAGE,
    OPERATIONS_VIEW,
    BILLING_VIEW, BILLING_MANAGE,
})

# What a platform support admin may do on ANY restaurant: read only.
READ_ONLY_PERMISSIONS = frozenset(p for p in ALL_PERMISSIONS if p.endswith(".view"))

ROLE_PERMISSIONS: dict[str, frozenset[str]] = {
    OWNER: ALL_PERMISSIONS,
    MANAGER: frozenset({
        RESTAURANT_VIEW, RESTAURANT_MANAGE,
        BOOKINGS_VIEW, BOOKINGS_MANAGE,
        CONVERSATIONS_VIEW, CONVERSATIONS_MANAGE, ORDERS_VIEW, ORDERS_MANAGE,
        SUPPORT_VIEW, SUPPORT_MANAGE, INVENTORY_VIEW, INVENTORY_STOCK, INVENTORY_MANAGE, OPERATIONS_VIEW,
        BILLING_VIEW,
    }),
    FRONT_DESK: frozenset({
        RESTAURANT_VIEW, BOOKINGS_VIEW, BOOKINGS_MANAGE, CONVERSATIONS_VIEW, CONVERSATIONS_MANAGE,
        ORDERS_VIEW, ORDERS_MANAGE, SUPPORT_VIEW, SUPPORT_MANAGE,
    }),
    KITCHEN_STAFF: frozenset({RESTAURANT_VIEW, BOOKINGS_VIEW, ORDERS_VIEW, ORDERS_MANAGE,
                              INVENTORY_VIEW, INVENTORY_STOCK}),
    WAITER: frozenset({RESTAURANT_VIEW, BOOKINGS_VIEW, ORDERS_VIEW, ORDERS_MANAGE}),
    ACCOUNTANT: frozenset({RESTAURANT_VIEW, BILLING_VIEW, INVENTORY_VIEW}),
}

assert set(ROLE_PERMISSIONS) == set(RESTAURANT_ROLES)
assert all(perms <= ALL_PERMISSIONS for perms in ROLE_PERMISSIONS.values())


def role_has_permission(role: str, permission: str) -> bool:
    """Unknown roles and unknown permissions are always denied."""
    if permission not in ALL_PERMISSIONS:
        return False
    return permission in ROLE_PERMISSIONS.get(role, frozenset())
