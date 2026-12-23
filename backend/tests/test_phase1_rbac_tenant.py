"""
Phase 1 RBAC and multi-tenant isolation. Every restaurant-scoped request
must resolve the caller's tenant membership and role from the server-side
AdminRestaurantAccess rows — never from the restaurant_id in the URL.
"""

import pytest
from fastapi.testclient import TestClient

from app import authz, models, roles
from app.auth import AdminIdentity
from app.main import app
from phase1_support import create_password_user, login, unique_email

PASSWORD = "tenant isolation passphrase"


@pytest.fixture()
def session_for():
    """Factory: a signed-in https TestClient (CSRF header preset) per
    email; every client is closed at teardown."""
    opened = []

    def _make(email):
        client = TestClient(app, base_url="https://testserver")
        client.__enter__()
        opened.append(client)
        response = login(client, email, PASSWORD)
        assert response.status_code == 200, response.text
        client.headers["X-CSRF-Token"] = response.json()["csrf_token"]
        return client

    yield _make
    for client in opened:
        client.__exit__(None, None, None)


@pytest.fixture()
def tenant_a(client, admin_headers):
    response = client.post(
        "/admin/platform/restaurants",
        json={"name": "Tenant A", "address": "1 A St", "phone": "0100", "email": "a@example.com"},
        headers=admin_headers,
    )
    return response.json()["restaurant"]["id"]


@pytest.fixture()
def tenant_b(client, admin_headers):
    response = client.post(
        "/admin/platform/restaurants",
        json={"name": "Tenant B", "address": "1 B St", "phone": "0200", "email": "b@example.com"},
        headers=admin_headers,
    )
    restaurant_id = response.json()["restaurant"]["id"]
    client.post(f"/admin/restaurant/{restaurant_id}/menu",
                json={"category": "Mains", "name": "Secret Dish", "price": 9.5}, headers=admin_headers)
    return restaurant_id


def _user(db, role, *restaurant_ids, platform_role=None):
    email = unique_email(role or platform_role)
    create_password_user(db, email, PASSWORD, restaurant_roles=[(r, role) for r in restaurant_ids],
                         platform_role=platform_role)
    return email


# --- Tenant isolation ---

def test_owner_can_read_and_update_own_restaurant(session_for, db, tenant_a):
    owner = session_for(_user(db, "owner", tenant_a))
    assert owner.get(f"/admin/restaurant/{tenant_a}").status_code == 200
    assert owner.patch(f"/admin/restaurant/{tenant_a}", json={"phone": "0999"}).status_code == 200


def test_cross_tenant_read_is_indistinguishable_from_missing(session_for, db, tenant_a, tenant_b):
    owner = session_for(_user(db, "owner", tenant_a))
    other = owner.get(f"/admin/restaurant/{tenant_b}")
    missing = owner.get("/admin/restaurant/987654321")
    assert other.status_code == missing.status_code == 404
    assert other.json() == missing.json()
    assert owner.get(f"/admin/restaurant/{tenant_b}/menu").status_code == 404
    assert owner.get(f"/admin/restaurant/{tenant_b}/bookings").status_code == 404
    assert owner.get(f"/admin/restaurant/{tenant_b}/conversations").status_code == 404
    assert owner.get(f"/admin/restaurant/{tenant_b}/subscription").status_code == 404


def test_cross_tenant_writes_and_deletes_are_rejected(session_for, db, tenant_a, tenant_b):
    owner = session_for(_user(db, "owner", tenant_a))
    db.expire_all()
    dish = db.query(models.MenuItem).filter_by(restaurant_id=tenant_b).first()
    assert owner.patch(f"/admin/restaurant/{tenant_b}", json={"phone": "hacked"}).status_code == 404
    assert owner.post(f"/admin/restaurant/{tenant_b}/menu",
                      json={"category": "x", "name": "x", "price": 1}).status_code == 404
    assert owner.patch(f"/admin/restaurant/{tenant_b}/menu/{dish.id}", json={"price": 0.01}).status_code == 404
    assert owner.delete(f"/admin/restaurant/{tenant_b}/menu/{dish.id}").status_code == 404
    assert owner.post(f"/admin/restaurant/{tenant_b}/checkout-session").status_code == 404
    db.expire_all()
    assert db.query(models.MenuItem).filter_by(id=dish.id).one().price == 9.5
    assert db.query(models.Restaurant).filter_by(id=tenant_b).one().phone == "0200"


def test_forged_restaurant_id_in_own_path_resource_is_rejected(session_for, db, tenant_a, tenant_b):
    """A menu item belonging to tenant B, addressed through tenant A's own
    path, must not be reachable either."""
    owner = session_for(_user(db, "owner", tenant_a))
    dish = db.query(models.MenuItem).filter_by(restaurant_id=tenant_b).first()
    assert owner.patch(f"/admin/restaurant/{tenant_a}/menu/{dish.id}", json={"price": 0.01}).status_code == 404
    assert owner.delete(f"/admin/restaurant/{tenant_a}/menu/{dish.id}").status_code == 404


def test_owner_with_two_restaurants_switches_securely(session_for, db, tenant_a, tenant_b, client, admin_headers):
    third = client.post("/admin/platform/restaurants", json={
        "name": "Tenant C", "address": "c", "phone": "c", "email": "c@example.com"}, headers=admin_headers
    ).json()["restaurant"]["id"]
    owner = session_for(_user(db, "owner", tenant_a, third))
    me = owner.get("/admin/me").json()
    assert sorted(me["restaurant_ids"]) == sorted([tenant_a, third])
    assert owner.get(f"/admin/restaurant/{tenant_a}").status_code == 200
    assert owner.get(f"/admin/restaurant/{third}").status_code == 200
    assert owner.get(f"/admin/restaurant/{tenant_b}").status_code == 404


def test_revoked_grant_takes_effect_immediately_for_a_livesession_for(session_for, db, tenant_a, client, admin_headers):
    email = _user(db, "owner", tenant_a)
    owner = session_for(email)
    user_id = db.query(models.AdminUser).filter_by(email=email).one().id
    assert owner.get(f"/admin/restaurant/{tenant_a}").status_code == 200
    client.delete(f"/admin/platform/admin-users/{user_id}/restaurants/{tenant_a}", headers=admin_headers)
    assert owner.get(f"/admin/restaurant/{tenant_a}").status_code == 404


# --- Role permissions ---

@pytest.mark.parametrize("role, method, path_suffix, body, expected", [
    ("manager", "patch", "", {"phone": "1"}, 200),
    ("manager", "post", "/checkout-session", None, 403),
    ("manager", "get", "/subscription", None, 200),
    ("front_desk", "get", "/bookings", None, 200),
    ("front_desk", "patch", "", {"phone": "1"}, 403),
    ("front_desk", "get", "/subscription", None, 403),
    ("kitchen_staff", "get", "/menu", None, 200),
    ("kitchen_staff", "post", "/menu", {"category": "x", "name": "x", "price": 1}, 403),
    ("kitchen_staff", "get", "/conversations", None, 403),
    ("waiter", "get", "/opening-hours", None, 200),
    ("waiter", "delete", "/faqs/1", None, 403),
    ("accountant", "get", "/subscription", None, 200),
    ("accountant", "patch", "", {"phone": "1"}, 403),
    ("accountant", "get", "/bookings", None, 403),
])
def test_role_permission_matrix_is_enforced_server_side(session_for, db, tenant_a, role, method, path_suffix, body, expected):
    user = session_for(_user(db, role, tenant_a))
    kwargs = {"json": body} if body is not None else {}
    response = getattr(user, method)(f"/admin/restaurant/{tenant_a}{path_suffix}", **kwargs)
    assert response.status_code == expected, response.text


def test_owner_may_start_a_plan_change_checkout(session_for, db, tenant_a):
    owner = session_for(_user(db, "owner", tenant_a))
    assert owner.post(f"/admin/restaurant/{tenant_a}/checkout-session").status_code == 200


def test_roles_apply_to_api_key_admins_too(client, admin_headers, tenant_a):
    created = client.post("/admin/platform/admin-users", json={
        "label": "desk", "restaurant_ids": [tenant_a], "role": "front_desk"}, headers=admin_headers).json()
    headers = {"X-Admin-API-Key": created["api_key"]}
    assert client.get(f"/admin/restaurant/{tenant_a}/bookings", headers=headers).status_code == 200
    assert client.patch(f"/admin/restaurant/{tenant_a}", json={"phone": "1"}, headers=headers).status_code == 403


def test_unknown_permission_and_role_are_denied():
    assert roles.role_has_permission("owner", "kitchen.fire_everyone") is False
    assert roles.role_has_permission("chef_supreme", roles.RESTAURANT_VIEW) is False
    with pytest.raises(ValueError):
        authz.require_restaurant_access(1, None, AdminIdentity(is_superadmin=True), permission="not.real")


def test_existing_grants_default_to_owner_so_existing_admins_keep_full_access(db, tenant_a, client, admin_headers):
    created = client.post("/admin/platform/admin-users", json={
        "label": "legacy", "restaurant_ids": [tenant_a]}, headers=admin_headers).json()
    # Receptionist Task 17: each grant also lists its permissions (from app/roles.py).
    from app.roles import ROLE_PERMISSIONS
    assert created["restaurant_access"] == [{"restaurant_id": tenant_a, "role": "owner",
                                             "permissions": sorted(ROLE_PERMISSIONS["owner"])}]


# --- Privilege escalation ---

def test_restaurant_users_cannot_use_platform_endpoints(session_for, db, tenant_a, tenant_b):
    owner = session_for(_user(db, "owner", tenant_a))
    me_id = owner.get("/admin/me").json()
    assert owner.get("/admin/platform/restaurants").status_code == 403
    assert owner.post("/admin/platform/admin-users", json={
        "label": "x", "restaurant_ids": [tenant_b]}).status_code == 403
    user_id = db.query(models.AdminUser).filter_by(email=me_id["email"]).one().id
    assert owner.post(f"/admin/platform/admin-users/{user_id}/restaurants/{tenant_b}").status_code == 403
    assert owner.post(f"/admin/platform/admin-users/{user_id}/restaurants/{tenant_a}",
                      json={"role": "owner"}).status_code == 403
    assert owner.patch(f"/admin/platform/restaurants/{tenant_a}/subscription", json={"plan_code": "pro"}).status_code == 403


def test_no_api_input_can_set_a_platform_role(client, admin_headers, tenant_a, db):
    created = client.post("/admin/platform/admin-users", json={
        "label": "sneaky", "restaurant_ids": [tenant_a], "platform_role": "super_admin"}, headers=admin_headers).json()
    client.patch(f"/admin/platform/admin-users/{created['id']}", json={"platform_role": "super_admin"},
                 headers=admin_headers)
    db.expire_all()
    assert db.query(models.AdminUser).filter_by(id=created["id"]).one().platform_role is None


def test_invalid_role_assignment_is_rejected(client, admin_headers, tenant_a):
    response = client.post("/admin/platform/admin-users", json={
        "label": "x", "restaurant_ids": [tenant_a], "role": "super_admin"}, headers=admin_headers)
    assert response.status_code == 422


def test_platform_role_is_ignored_on_the_api_key_path(client, admin_headers, tenant_a, db):
    created = client.post("/admin/platform/admin-users", json={
        "label": "keyed", "restaurant_ids": [tenant_a]}, headers=admin_headers).json()
    user = db.query(models.AdminUser).filter_by(id=created["id"]).one()
    user.platform_role = "super_admin"
    db.commit()
    headers = {"X-Admin-API-Key": created["api_key"]}
    assert client.get("/admin/platform/restaurants", headers=headers).status_code == 403
    assert client.get("/admin/me", headers=headers).json()["is_superadmin"] is False


# --- Platform roles (database-backed) ---

def test_support_admin_is_read_only_everywhere(session_for, db, tenant_a, tenant_b):
    support = session_for(_user(db, None, platform_role="support_admin"))
    assert support.get("/admin/platform/restaurants").status_code == 200
    assert support.get("/admin/platform/audit-events").status_code == 200
    assert support.get("/admin/platform/signups").status_code == 200
    assert support.get(f"/admin/restaurant/{tenant_b}").status_code == 200
    assert support.get(f"/admin/restaurant/{tenant_b}/subscription").status_code == 200
    assert support.patch(f"/admin/restaurant/{tenant_b}", json={"phone": "x"}).status_code == 403
    assert support.post(f"/admin/restaurant/{tenant_b}/checkout-session").status_code == 403
    assert support.post("/admin/platform/restaurants", json={
        "name": "n", "address": "a", "phone": "p", "email": "e@example.com"}).status_code == 403
    me = support.get("/admin/me").json()
    assert me["platform_role"] == "support_admin" and me["is_superadmin"] is False


def test_database_super_admin_session_has_platform_powers_with_csrf(session_for, db, tenant_a):
    super_admin = session_for(_user(db, None, platform_role="super_admin"))
    assert super_admin.get("/admin/me").json()["is_superadmin"] is True
    ok = super_admin.post("/admin/platform/restaurants", json={
        "name": "By DB super admin", "address": "a", "phone": "p", "email": "e@example.com"})
    assert ok.status_code == 201
    del super_admin.headers["X-CSRF-Token"]
    no_csrf = super_admin.post("/admin/platform/restaurants", json={
        "name": "No CSRF", "address": "a", "phone": "p", "email": "e@example.com"})
    assert no_csrf.status_code == 403


# --- Platform audit trail ---

def test_platform_writes_are_audited_without_secrets(client, admin_headers, tenant_a, db):
    created = client.post("/admin/platform/admin-users", json={
        "label": "audited", "restaurant_ids": [tenant_a], "role": "manager"}, headers=admin_headers).json()
    client.post(f"/admin/platform/admin-users/{created['id']}/rotate-key", headers=admin_headers)
    client.post(f"/admin/platform/admin-users/{created['id']}/restaurants/{tenant_a}",
                json={"role": "accountant"}, headers=admin_headers)
    events = client.get(f"/admin/platform/audit-events?restaurant_id={tenant_a}", headers=admin_headers).json()
    actions = [e["action"] for e in events]
    assert "platform.restaurant_role_changed" in actions
    assert "platform.restaurant_access_granted" in actions
    all_events = client.get("/admin/platform/audit-events?limit=500", headers=admin_headers).json()
    blob = str(all_events)
    assert created["api_key"] not in blob
    assert created["api_key"].split(".", 1)[1] not in blob
    rotated = [e for e in all_events if e["action"] == "platform.admin_user_key_rotated"]
    assert rotated and rotated[0]["actor_type"] == "superadmin_key"


def test_audit_details_drop_sensitive_keys(db):
    from app.audit import record_audit_event
    record_audit_event(db, "test.sensitive", actor_type="system",
                       details={"password": "p", "token": "t", "session_id": "s", "safe": 1})
    db.commit()
    row = db.query(models.AuditEvent).filter_by(action="test.sensitive").order_by(models.AuditEvent.id.desc()).first()
    assert row.details == '{"safe": 1}'


def test_deleting_a_widget_origin_returns_its_confirmation(client, admin_headers, tenant_a):
    """Regression: this handler used to end without a return (its log line
    and response had been misplaced as unreachable code elsewhere), so it
    answered `null`."""
    client.post(f"/admin/restaurant/{tenant_a}/widget-config", json={}, headers=admin_headers)
    created = client.post(f"/admin/restaurant/{tenant_a}/widget-config/origins",
                          json={"origin": "https://tenant-a.example.com"}, headers=admin_headers)
    assert created.status_code in (200, 201), created.text
    origin_id = created.json()["id"]
    response = client.delete(f"/admin/restaurant/{tenant_a}/widget-config/origins/{origin_id}", headers=admin_headers)
    assert response.status_code == 200
    assert response.json() == {"message": "Allowed origin removed", "origin_id": origin_id}
