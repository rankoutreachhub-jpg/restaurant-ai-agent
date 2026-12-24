"""
Platform-level admin endpoints (Stage 3 Step 3 — multi-tenant
authorization): onboarding restaurants and issuing/managing
restaurant-scoped admin keys.

Every write route here requires a platform super admin — the
ADMIN_API_KEY / ADMIN_API_KEY_PREVIOUS key (see app/auth.py), or a
session-authenticated user whose AdminUser.platform_role is
"super_admin". A platform support admin may use the read-only (GET)
routes only. A restaurant-scoped user, whatever their role and however
many restaurants they hold, is never accepted here (403). This is what
stops a restaurant user from creating other admin users, assigning
roles, or granting themselves access to a restaurant they don't already
have. The method-based split is enforced once, router-wide, by
app/auth.py:require_platform_access, so a future write route cannot be
accidentally exposed to support admins.

Plaintext admin-user API keys are only ever present in the response
body of the create and rotate-key endpoints below, exactly once each —
see app/admin_keys.py for why only a hash is stored, and app/models.py
(AdminUser) for the storage shape.

Every write here also records an AuditEvent (app/audit.py) in the same
transaction — the platform-level audit trail.
"""

import logging
from typing import Optional

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from .. import mfa, models, schemas
from ..account_provisioning import attempt_activation_send_in_new_session, request_activation_resend
from ..admin_keys import generate_key
from ..audit import record_audit_event
from ..auth import AdminIdentity, get_current_admin, require_platform_access
from ..database import get_db
from ..login_protection import revoke_trusted_devices
from ..onboarding_status import compute_onboarding_statuses, compute_restaurant_onboarding_status

from ..paddle_webhooks import event_payload, reconcile_unassociated_event, restaurant_indicated_by_event
from ..rate_limit import admin_rate_limiter
from ..sessions import revoke_all_sessions
from ..subscription_enforcement import (
    check_admin_user_quota,
    check_whatsapp_allowed,
    record_subscription_change_event,
)
from ..subscriptions import create_subscription_for_restaurant
from ..widget_keys import generate_widget_key

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/admin/platform",
    tags=["Admin - Platform"],
    dependencies=[Depends(admin_rate_limiter), Depends(require_platform_access)],
)


def _admin_user_out(admin_user: models.AdminUser) -> dict:
    return {
        "id": admin_user.id,
        "label": admin_user.label,
        "is_active": admin_user.is_active,
        "created_at": admin_user.created_at,
        "email": admin_user.email,
        "restaurant_ids": sorted(
            access.restaurant_id for access in admin_user.restaurant_access
        ),
        "restaurant_access": sorted(
            ({"restaurant_id": a.restaurant_id, "role": a.role} for a in admin_user.restaurant_access),
            key=lambda item: item["restaurant_id"],
        ),
    }


def _get_admin_user_or_404(db: Session, admin_user_id: int) -> models.AdminUser:
    admin_user = (
        db.query(models.AdminUser).filter(models.AdminUser.id == admin_user_id).first()
    )
    if not admin_user:
        raise HTTPException(status_code=404, detail="Admin user not found")
    return admin_user


def _get_restaurant_or_404(db: Session, restaurant_id: int) -> models.Restaurant:
    restaurant = (
        db.query(models.Restaurant).filter(models.Restaurant.id == restaurant_id).first()
    )
    if not restaurant:
        raise HTTPException(status_code=404, detail="Restaurant not found")
    return restaurant


# =========================================================
# ONBOARD A RESTAURANT
# =========================================================

@router.post("/restaurants", status_code=201)
def create_restaurant(
    data: schemas.RestaurantCreate,
    db: Session = Depends(get_db),
    current_admin: AdminIdentity = Depends(get_current_admin),
):
    restaurant = models.Restaurant(
        name=data.name,
        address=data.address,
        phone=data.phone,
        email=data.email,
        map_link=data.map_link,
        parking_notes=data.parking_notes,
        seating_capacity=data.seating_capacity,
    )
    db.add(restaurant)
    db.flush()  # assign restaurant.id without committing yet

    # Jantar SaaS Phase 2: every restaurant must have exactly one
    # Subscription row (Phase 1's documented gap for restaurants
    # created after that migration ran) — created here, in the same
    # transaction as the restaurant itself, so either both are
    # committed together or neither is.
    create_subscription_for_restaurant(db, restaurant, commit=False)

    # Onboarding hardening: every restaurant must also have exactly one
    # WidgetConfig row from the moment it's created, mirroring the
    # Subscription treatment above — same "commit=False, same
    # transaction" reasoning, so a restaurant can never end up with one
    # but not the other. is_active is explicitly False (overriding the
    # model's own default of True): widget_cors_middleware only blocks
    # *browser* cross-origin requests missing from WidgetAllowedOrigin
    # (see that module's docstring — a request with no Origin header,
    # e.g. curl or server-to-server, passes through untouched), so an
    # active-by-default widget_key would already be a fully working
    # public chat/booking endpoint the instant it's generated, before
    # the restaurant has configured anything. Every other field is left
    # unset so the model's own column defaults apply (primary_language
    # "en-GB", booking_enabled True) — no restaurant-specific branding
    # (welcome_message/logo_url/accent_color) is invented here; the
    # restaurant admin sets those from the existing Widget tab, whose
    # is_active checkbox already lets them flip this on when ready.
    widget_config = models.WidgetConfig(
        restaurant_id=restaurant.id,
        widget_key=generate_widget_key(),
        is_active=False,
    )
    db.add(widget_config)

    record_audit_event(db, "platform.restaurant_created", actor=current_admin, restaurant_id=restaurant.id)

    db.commit()
    db.refresh(restaurant)

    logger.info("Restaurant onboarded (id=%s)", restaurant.id)

    return {
        "message": "Restaurant created successfully",
        "restaurant": {
            "id": restaurant.id,
            "name": restaurant.name,
            "address": restaurant.address,
            "phone": restaurant.phone,
            "email": restaurant.email,
            "map_link": restaurant.map_link,
            "parking_notes": restaurant.parking_notes,
            "seating_capacity": restaurant.seating_capacity,
        },
    }


# =========================================================
# LIST RESTAURANTS (Stage 3 Step 6A: powers the dashboard's
# restaurant switcher/onboarding screen for a superadmin)
# =========================================================

@router.get("/restaurants", response_model=list[schemas.RestaurantWithSubscriptionOut])
def list_restaurants(db: Session = Depends(get_db)):
    restaurants = db.query(models.Restaurant).order_by(models.Restaurant.id).all()

    # Additive fields only (Jantar SaaS Phase 2) — looked up separately
    # rather than via a Restaurant.subscription relationship, so
    # models.Restaurant itself needs no change. A restaurant with no
    # subscription row (not expected after Phase 2, see
    # create_restaurant above, but possible for one onboarded in the
    # gap between the Phase 1 migration and this deploy) degrades to
    # null fields rather than a 500.
    subscriptions_by_restaurant_id = {
        s.restaurant_id: s
        for s in db.query(models.Subscription)
        .filter(models.Subscription.restaurant_id.in_([r.id for r in restaurants]))
        .all()
    }

    return [
        schemas.RestaurantWithSubscriptionOut(
            id=r.id,
            name=r.name,
            address=r.address,
            phone=r.phone,
            email=r.email,
            map_link=r.map_link,
            parking_notes=r.parking_notes,
            seating_capacity=r.seating_capacity,
            plan_code=(subscriptions_by_restaurant_id[r.id].plan_code if r.id in subscriptions_by_restaurant_id else None),
            subscription_status=(subscriptions_by_restaurant_id[r.id].status if r.id in subscriptions_by_restaurant_id else None),
        )
        for r in restaurants
    ]


# =========================================================
# ONBOARDING READINESS CHECKLIST (superadmin-only, read-only — see
# app/onboarding_status.py for exactly which checks are computed and
# which ones are blocking vs. informational). Reuses this router's own
# require_superadmin dependency (declared above on `router`); no new
# authentication path and no new database table.
# =========================================================

@router.get(
    "/restaurants/onboarding-status",
    response_model=list[schemas.RestaurantOnboardingStatusOut],
)
def list_restaurants_onboarding_status(db: Session = Depends(get_db)):
    restaurants = db.query(models.Restaurant).order_by(models.Restaurant.id).all()
    # One batched load for every restaurant (Receptionist Task 16): a fixed
    # number of queries instead of ~7 per restaurant.
    return compute_onboarding_statuses(db, restaurants, all_restaurants=True)


@router.get(
    "/restaurants/{restaurant_id}/onboarding-status",
    response_model=schemas.RestaurantOnboardingStatusOut,
)
def get_restaurant_onboarding_status(restaurant_id: int, db: Session = Depends(get_db)):
    restaurant = _get_restaurant_or_404(db, restaurant_id)
    return compute_restaurant_onboarding_status(db, restaurant)


# =========================================================
# WHATSAPP NUMBER MAPPING (Stage 3 Step 6B: one WhatsApp
# phone_number_id per restaurant — see app/models.py:WhatsAppNumber)
# =========================================================

@router.post(
    "/restaurants/{restaurant_id}/whatsapp-number",
    response_model=schemas.WhatsAppNumberOut,
    status_code=201,
)
def set_whatsapp_number(
    restaurant_id: int,
    data: schemas.WhatsAppNumberCreate,
    db: Session = Depends(get_db),
    current_admin: AdminIdentity = Depends(get_current_admin),
):
    """
    Creates or replaces the ONE WhatsApp number mapping for this
    restaurant (v1 architecture: exactly one per restaurant — POST is
    an upsert, since there is nothing to PATCH partially and no
    separate create-only endpoint). Rejects (409) a phone_number_id
    already mapped to a DIFFERENT restaurant — phone_number_id is
    globally unique, so that would silently misroute every future
    message from that WhatsApp number.
    """
    _get_restaurant_or_404(db, restaurant_id)
    # Jantar SaaS Phase 3: creating/replacing a mapping is gated by plan
    # (Product Decision #5); deleting one below is deliberately not.
    check_whatsapp_allowed(db, restaurant_id)

    conflicting = (
        db.query(models.WhatsAppNumber)
        .filter(
            models.WhatsAppNumber.phone_number_id == data.phone_number_id,
            models.WhatsAppNumber.restaurant_id != restaurant_id,
        )
        .first()
    )
    if conflicting:
        raise HTTPException(
            status_code=409,
            detail="This WhatsApp phone_number_id is already mapped to a different restaurant.",
        )

    mapping = (
        db.query(models.WhatsAppNumber)
        .filter(models.WhatsAppNumber.restaurant_id == restaurant_id)
        .first()
    )
    if mapping:
        mapping.phone_number_id = data.phone_number_id
        mapping.display_phone_number = data.display_phone_number
    else:
        mapping = models.WhatsAppNumber(
            restaurant_id=restaurant_id,
            phone_number_id=data.phone_number_id,
            display_phone_number=data.display_phone_number,
        )
        db.add(mapping)

    record_audit_event(db, "platform.whatsapp_number_mapped", actor=current_admin, restaurant_id=restaurant_id)
    db.commit()
    db.refresh(mapping)

    logger.info("WhatsApp number mapped (restaurant_id=%s)", restaurant_id)
    return mapping


@router.delete("/restaurants/{restaurant_id}/whatsapp-number")
def delete_whatsapp_number(
    restaurant_id: int,
    db: Session = Depends(get_db),
    current_admin: AdminIdentity = Depends(get_current_admin),
):
    _get_restaurant_or_404(db, restaurant_id)

    mapping = (
        db.query(models.WhatsAppNumber)
        .filter(models.WhatsAppNumber.restaurant_id == restaurant_id)
        .first()
    )
    if mapping:
        db.delete(mapping)
        record_audit_event(db, "platform.whatsapp_number_unmapped", actor=current_admin, restaurant_id=restaurant_id)
        db.commit()
        logger.info("WhatsApp number unmapped (restaurant_id=%s)", restaurant_id)
        return {"message": "WhatsApp number mapping removed"}

    return {"message": "No WhatsApp number was mapped"}


# =========================================================
# CREATE ADMIN USER (issues a scoped key, shown once)
# =========================================================

@router.post("/admin-users", response_model=schemas.AdminUserCreateOut, status_code=201)
def create_admin_user(
    data: schemas.AdminUserCreate,
    db: Session = Depends(get_db),
    current_admin: AdminIdentity = Depends(get_current_admin),
):
    # Validate every requested restaurant_id exists before creating
    # anything, so we never partially create an admin user with a
    # dangling/nonexistent grant.
    for restaurant_id in data.restaurant_ids:
        _get_restaurant_or_404(db, restaurant_id)

    # Jantar SaaS Phase 3: each target restaurant's max_admin_users cap
    # (Product Decision #4) — checked for every distinct restaurant this
    # new admin user would be granted, before creating anything.
    for restaurant_id in set(data.restaurant_ids):
        check_admin_user_quota(db, restaurant_id)

    plaintext_key, key_id, key_hash = generate_key()

    admin_user = models.AdminUser(key_id=key_id, key_hash=key_hash, label=data.label)
    db.add(admin_user)
    db.flush()  # assign admin_user.id without committing yet

    for restaurant_id in set(data.restaurant_ids):
        db.add(models.AdminRestaurantAccess(
            admin_user_id=admin_user.id, restaurant_id=restaurant_id, role=data.role,
        ))
        record_audit_event(
            db, "platform.restaurant_access_granted", actor=current_admin, restaurant_id=restaurant_id,
            details={"admin_user_id": admin_user.id, "role": data.role},
        )

    record_audit_event(
        db, "platform.admin_user_created", actor=current_admin,
        details={"admin_user_id": admin_user.id, "key_id": key_id},
    )
    db.commit()
    db.refresh(admin_user)

    logger.info(
        "Admin user created (id=%s key_id=%s restaurant_ids=%s)",
        admin_user.id,
        key_id,
        sorted(set(data.restaurant_ids)),
    )

    return {**_admin_user_out(admin_user), "api_key": plaintext_key}


# =========================================================
# LIST / GET ADMIN USERS (never returns key material)
# =========================================================

@router.get("/admin-users", response_model=list[schemas.AdminUserOut])
def list_admin_users(db: Session = Depends(get_db)):
    admin_users = db.query(models.AdminUser).order_by(models.AdminUser.id).all()
    return [_admin_user_out(a) for a in admin_users]


@router.get("/admin-users/{admin_user_id}", response_model=schemas.AdminUserOut)
def get_admin_user(admin_user_id: int, db: Session = Depends(get_db)):
    admin_user = _get_admin_user_or_404(db, admin_user_id)
    return _admin_user_out(admin_user)


# =========================================================
# UPDATE ADMIN USER (deactivate/reactivate, relabel)
# =========================================================

@router.patch("/admin-users/{admin_user_id}", response_model=schemas.AdminUserOut)
def update_admin_user(
    admin_user_id: int,
    data: schemas.AdminUserUpdate,
    db: Session = Depends(get_db),
    current_admin: AdminIdentity = Depends(get_current_admin),
):
    admin_user = _get_admin_user_or_404(db, admin_user_id)

    updates = data.model_dump(exclude_unset=True)
    for field, value in updates.items():
        setattr(admin_user, field, value)

    # A deactivated user's sessions already stop authenticating (the
    # session check re-reads is_active every request); revoking them as
    # well makes that permanent even if the user is later reactivated.
    revoked = revoke_all_sessions(db, admin_user.id) if updates.get("is_active") is False else 0
    record_audit_event(
        db, "platform.admin_user_updated", actor=current_admin,
        details={"admin_user_id": admin_user.id, "fields": sorted(updates), "sessions_revoked": revoked},
    )
    db.commit()
    db.refresh(admin_user)

    logger.info(
        "Admin user updated (id=%s is_active=%s)", admin_user.id, admin_user.is_active
    )

    return _admin_user_out(admin_user)


# =========================================================
# ROTATE ADMIN USER'S KEY (immediate — old key stops working right away)
# =========================================================

@router.post("/admin-users/{admin_user_id}/rotate-key", response_model=schemas.AdminUserCreateOut)
def rotate_admin_user_key(
    admin_user_id: int,
    db: Session = Depends(get_db),
    current_admin: AdminIdentity = Depends(get_current_admin),
):
    admin_user = _get_admin_user_or_404(db, admin_user_id)

    plaintext_key, key_id, key_hash = generate_key()
    admin_user.key_id = key_id
    admin_user.key_hash = key_hash

    record_audit_event(
        db, "platform.admin_user_key_rotated", actor=current_admin,
        details={"admin_user_id": admin_user.id, "new_key_id": key_id},
    )
    db.commit()
    db.refresh(admin_user)

    logger.info("Admin user key rotated (id=%s new_key_id=%s)", admin_user.id, key_id)

    return {**_admin_user_out(admin_user), "api_key": plaintext_key}


# =========================================================
# SESSIONS AND MFA (Receptionist Task 19)
# =========================================================

@router.post("/admin-users/{admin_user_id}/revoke-sessions", response_model=schemas.GenericMessageOut)
def revoke_admin_user_sessions(
    admin_user_id: int,
    db: Session = Depends(get_db),
    current_admin: AdminIdentity = Depends(get_current_admin),
):
    """Signs the user out everywhere (every session and trusted device)."""
    admin_user = _get_admin_user_or_404(db, admin_user_id)
    revoked = revoke_all_sessions(db, admin_user.id)
    revoke_trusted_devices(db, admin_user.id)
    record_audit_event(db, "platform.admin_sessions_revoked", actor=current_admin,
                       details={"admin_user_id": admin_user.id, "sessions_revoked": revoked})
    db.commit()
    logger.info("Admin user sessions revoked (id=%s count=%s)", admin_user.id, revoked)
    return {"message": f"Signed out of {revoked} session(s)."}


@router.post("/admin-users/{admin_user_id}/reset-mfa", response_model=schemas.GenericMessageOut)
def reset_admin_user_mfa(
    admin_user_id: int,
    db: Session = Depends(get_db),
    current_admin: AdminIdentity = Depends(get_current_admin),
):
    """For an admin who lost their authenticator AND recovery codes: removes
    their MFA and signs them out everywhere; at their next password sign-in
    they must enroll again. Never your own account -- that would let a stolen
    session replace the authenticator."""
    admin_user = _get_admin_user_or_404(db, admin_user_id)
    if current_admin.admin_user_id == admin_user.id:
        raise HTTPException(status_code=409, detail="Another super admin must reset your MFA.")
    mfa.reset(db, admin_user.id)
    revoked = revoke_all_sessions(db, admin_user.id)
    revoke_trusted_devices(db, admin_user.id)
    record_audit_event(db, "platform.admin_mfa_reset", actor=current_admin,
                       details={"admin_user_id": admin_user.id, "sessions_revoked": revoked})
    db.commit()
    logger.info("Admin user MFA reset (id=%s)", admin_user.id)
    return {"message": "MFA reset. They must set it up again at their next sign-in."}


# =========================================================
# GRANT / REVOKE A RESTAURANT SCOPE
# =========================================================

@router.post("/admin-users/{admin_user_id}/restaurants/{restaurant_id}", response_model=schemas.AdminUserOut)
def grant_restaurant_access(
    admin_user_id: int,
    restaurant_id: int,
    data: Optional[schemas.RestaurantAccessGrant] = None,
    db: Session = Depends(get_db),
    current_admin: AdminIdentity = Depends(get_current_admin),
):
    """Grants access (default role "owner", preserving the pre-Phase-1
    no-body behaviour), or — when a body names a different role for an
    already-existing grant — changes that grant's role. Role assignment
    exists ONLY here and in create_admin_user, both superadmin-only."""
    admin_user = _get_admin_user_or_404(db, admin_user_id)
    _get_restaurant_or_404(db, restaurant_id)
    requested_role = data.role if data is not None else None

    existing = (
        db.query(models.AdminRestaurantAccess)
        .filter(
            models.AdminRestaurantAccess.admin_user_id == admin_user_id,
            models.AdminRestaurantAccess.restaurant_id == restaurant_id,
        )
        .first()
    )
    if not existing:
        # Jantar SaaS Phase 3: only a genuinely NEW grant is quota-checked
        # — re-granting an already-existing access stays a no-op, as before.
        check_admin_user_quota(db, restaurant_id)
        role = requested_role or "owner"
        db.add(models.AdminRestaurantAccess(admin_user_id=admin_user_id, restaurant_id=restaurant_id, role=role))
        record_audit_event(
            db, "platform.restaurant_access_granted", actor=current_admin, restaurant_id=restaurant_id,
            details={"admin_user_id": admin_user_id, "role": role},
        )
        db.commit()
        db.refresh(admin_user)
        logger.info(
            "Restaurant access granted (admin_user_id=%s restaurant_id=%s)",
            admin_user_id,
            restaurant_id,
        )
    elif requested_role is not None and requested_role != existing.role:
        old_role = existing.role
        existing.role = requested_role
        record_audit_event(
            db, "platform.restaurant_role_changed", actor=current_admin, restaurant_id=restaurant_id,
            details={"admin_user_id": admin_user_id, "old_role": old_role, "new_role": requested_role},
        )
        db.commit()
        db.refresh(admin_user)

    return _admin_user_out(admin_user)


@router.delete("/admin-users/{admin_user_id}/restaurants/{restaurant_id}", response_model=schemas.AdminUserOut)
def revoke_restaurant_access(
    admin_user_id: int,
    restaurant_id: int,
    db: Session = Depends(get_db),
    current_admin: AdminIdentity = Depends(get_current_admin),
):
    admin_user = _get_admin_user_or_404(db, admin_user_id)

    access = (
        db.query(models.AdminRestaurantAccess)
        .filter(
            models.AdminRestaurantAccess.admin_user_id == admin_user_id,
            models.AdminRestaurantAccess.restaurant_id == restaurant_id,
        )
        .first()
    )
    if access:
        db.delete(access)
        record_audit_event(
            db, "platform.restaurant_access_revoked", actor=current_admin, restaurant_id=restaurant_id,
            details={"admin_user_id": admin_user_id},
        )
        db.commit()
        db.refresh(admin_user)
        logger.info(
            "Restaurant access revoked (admin_user_id=%s restaurant_id=%s)",
            admin_user_id,
            restaurant_id,
        )

    return _admin_user_out(admin_user)


# =========================================================
# SUBSCRIPTION MANAGEMENT (Jantar SaaS Phase 2 — manual only; no
# payment provider, checkout, or enforcement yet — see app/plans.py
# and app/models.py:Subscription)
# =========================================================

def _get_subscription_or_404(db: Session, restaurant_id: int) -> models.Subscription:
    subscription = (
        db.query(models.Subscription)
        .filter(models.Subscription.restaurant_id == restaurant_id)
        .first()
    )
    if not subscription:
        raise HTTPException(status_code=404, detail="No subscription exists for this restaurant yet")
    return subscription


@router.get(
    "/restaurants/{restaurant_id}/subscription",
    response_model=schemas.SubscriptionAdminOut,
)
def get_restaurant_subscription_as_superadmin(restaurant_id: int, db: Session = Depends(get_db)):
    _get_restaurant_or_404(db, restaurant_id)
    return _get_subscription_or_404(db, restaurant_id)


@router.patch(
    "/restaurants/{restaurant_id}/subscription",
    response_model=schemas.SubscriptionAdminOut,
)
def update_restaurant_subscription(
    restaurant_id: int,
    data: schemas.SubscriptionAdminUpdate,
    db: Session = Depends(get_db),
    current_admin: AdminIdentity = Depends(get_current_admin),
):
    """
    Manual plan/status changes only, for as long as no payment provider
    is wired — plan_code and status are the only fields exposed here
    (validated against the fixed set of plans/lifecycle states by
    schemas.SubscriptionAdminUpdate's own typing). Provider-linked
    fields (billing_provider, provider_customer_id,
    provider_subscription_id, current_period_end) are deliberately not
    editable through this endpoint; those are for a future billing
    integration to set from real provider data, not for manual entry.
    """
    _get_restaurant_or_404(db, restaurant_id)
    subscription = _get_subscription_or_404(db, restaurant_id)

    old_plan_code = subscription.plan_code
    old_status = subscription.status

    updates = data.model_dump(exclude_unset=True)
    for field, value in updates.items():
        setattr(subscription, field, value)

    # Jantar SaaS Phase 3: records plan_code/status changes only (a no-op
    # PATCH resubmitting the same values writes nothing) — see
    # app/subscription_enforcement.py:record_subscription_change_event.
    # Rides along in this same transaction, committed together below.
    record_subscription_change_event(
        db, subscription, old_plan_code=old_plan_code, old_status=old_status
    )
    record_audit_event(
        db, "platform.subscription_updated", actor=current_admin, restaurant_id=restaurant_id,
        details={
            "old_plan_code": old_plan_code, "new_plan_code": subscription.plan_code,
            "old_status": old_status, "new_status": subscription.status,
        },
    )

    db.commit()
    db.refresh(subscription)

    logger.info(
        "Subscription updated (restaurant_id=%s plan_code=%s status=%s)",
        restaurant_id, subscription.plan_code, subscription.status,
    )
    return subscription


# =========================================================
# PLATFORM AUDIT TRAIL (read-only; super admin and support admin)
# =========================================================

@router.get("/audit-events", response_model=list[schemas.AuditEventOut])
def list_audit_events(
    restaurant_id: Optional[int] = Query(default=None),
    action: Optional[str] = Query(default=None, max_length=100),
    limit: int = Query(default=100, ge=1, le=500),
    db: Session = Depends(get_db),
):
    query = db.query(models.AuditEvent)
    if restaurant_id is not None:
        query = query.filter(models.AuditEvent.restaurant_id == restaurant_id)
    if action is not None:
        query = query.filter(models.AuditEvent.action == action)
    return query.order_by(models.AuditEvent.id.desc()).limit(limit).all()


# =========================================================
# SELF-SERVICE SIGNUPS (read: super + support admin; recovery: super admin)
# Surfaces activation-email outbox states — especially "uncertain" and
# "failed", which automation will never retry — for safe manual recovery.
# =========================================================

@router.get("/signups", response_model=list[schemas.PendingSignupAdminOut])
def list_signups(
    activation_status: Optional[str] = Query(default=None, max_length=20),
    limit: int = Query(default=100, ge=1, le=500),
    db: Session = Depends(get_db),
):
    query = db.query(models.PendingSignup)
    if activation_status is not None:
        query = query.filter(models.PendingSignup.activation_status == activation_status)
    return query.order_by(models.PendingSignup.id.desc()).limit(limit).all()


@router.post("/signups/{pending_signup_id}/resend-activation", response_model=schemas.ActivationResendOut)
def platform_resend_activation(
    pending_signup_id: int,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    current_admin: AdminIdentity = Depends(get_current_admin),
):
    """Same policy as the customer-facing resend (see
    app/account_provisioning.py:request_activation_resend): never a
    silent fresh key for an uncertain event — an uncertain or already-sent
    event is replaced by an explicit NEW activation event whose new link
    invalidates the old one."""
    row = db.query(models.PendingSignup).filter(models.PendingSignup.id == pending_signup_id).first()
    if row is None:
        raise HTTPException(status_code=404, detail="Signup not found")
    outcome = request_activation_resend(db, row)
    record_audit_event(
        db, "platform.activation_resend", actor=current_admin, restaurant_id=row.restaurant_id,
        details={"pending_signup_id": row.id, "outcome": outcome},
    )
    db.commit()
    if outcome in ("requeued_same_event", "redelivered_same_link", "reissued_new_event"):
        background_tasks.add_task(attempt_activation_send_in_new_session, row.id)
    return {"outcome": outcome}



# =========================================================
# PADDLE EVENT RECONCILIATION (review fix H2)
# A paid event that could not be associated (e.g. delivered after a
# checkout token expired) is surfaced here and can be applied — but ONLY
# to the restaurant its own signed custom_data points at. A super admin
# triggers it; nobody chooses the target. Read: super + support admin.
# =========================================================

@router.get("/paddle-events", response_model=list[schemas.PaddleEventAdminOut])
def list_paddle_events(
    unassociated: bool = Query(default=True),
    limit: int = Query(default=100, ge=1, le=500),
    db: Session = Depends(get_db),
):
    query = db.query(models.PaddleWebhookEvent)
    if unassociated:
        query = query.filter(
            models.PaddleWebhookEvent.restaurant_id.is_(None),
            models.PaddleWebhookEvent.applied.is_(False),
        )
    rows = query.order_by(models.PaddleWebhookEvent.id.desc()).limit(limit).all()
    return [
        schemas.PaddleEventAdminOut(
            id=r.id, event_id=r.event_id, event_type=r.event_type, occurred_at=r.occurred_at,
            provider_subscription_id=r.provider_subscription_id, restaurant_id=r.restaurant_id,
            applied=r.applied, created_at=r.created_at,
            indicated_restaurant_id=restaurant_indicated_by_event(db, event_payload(r)),
        )
        for r in rows
    ]


@router.post("/paddle-events/{paddle_event_id}/reconcile", response_model=schemas.PaddleEventReconcileOut)
def reconcile_paddle_event(
    paddle_event_id: int,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    current_admin: AdminIdentity = Depends(get_current_admin),
):
    row = db.query(models.PaddleWebhookEvent).filter(models.PaddleWebhookEvent.id == paddle_event_id).first()
    if row is None:
        raise HTTPException(status_code=404, detail="Paddle event not found")
    result = reconcile_unassociated_event(db, row)
    record_audit_event(
        db, "platform.paddle_event_reconcile", actor=current_admin, restaurant_id=result.get("restaurant_id"),
        details={"paddle_event_db_id": paddle_event_id, "outcome": result["outcome"]},
    )
    db.commit()
    if result.get("activation_queued_for") is not None:
        background_tasks.add_task(attempt_activation_send_in_new_session, result["activation_queued_for"])
    return schemas.PaddleEventReconcileOut(
        outcome=result["outcome"], restaurant_id=result.get("restaurant_id"), new_status=result.get("new_status"),
    )
