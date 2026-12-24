"""
Authentication and platform-level authorization for admin endpoints.

Two admin identities exist:

  1. Platform superadmin — a shared secret (ADMIN_API_KEY, set in .env,
     with an optional ADMIN_API_KEY_PREVIOUS during rotation) sent in
     the "X-Admin-API-Key" header. This is unchanged from Stage 1-2 and
     has implicit access to every restaurant — intended for platform
     operations (onboarding a restaurant, issuing its first scoped
     admin key), not routine day-to-day tenant admin work.

  2. Restaurant-scoped admin (Stage 3 Step 3) — a per-admin-user API key
     issued via the /admin/platform/admin-users endpoints (see
     app/routers/platform_admin.py and app/admin_keys.py), stored only
     as a salted hash, granting access to one or more specific
     restaurants via AdminRestaurantAccess rows (see app/models.py).
     Which restaurant_id(s) a given request may actually touch is then
     enforced by app/authz.require_restaurant_access — this module only
     answers "who is this", not "what may they touch".

  3. Password-authenticated session (Phase 1) — the `__Host-session`
     cookie issued by app/routers/auth_login.py / signup activation,
     resolved against a revocable AdminSession row (app/sessions.py).
     Consulted ONLY when no X-Admin-API-Key header is present, so every
     existing API-key client behaves exactly as before. State-changing
     requests on this path must also pass CSRF validation
     (app/csrf.py). AdminUser.platform_role (super_admin/support_admin)
     is honoured on this path only — never for an API key.

Shared security properties, preserved from the original design:
  - every candidate key is compared with a constant-time comparison to
    avoid leaking information via response-timing side channels
  - keys are only ever read from a header, never a query string or
    body, so they can't end up in server access logs or browser history
  - a missing key, a wrong key, and a deactivated/unknown scoped key all
    return the same 401 with no hint about which one it was
  - no key (superadmin or scoped) is ever included in a response body
    or a log line — only the fact that a request was rejected or, for
    scoped keys, which key_id (a public, non-secret handle) was used
"""

import logging
import secrets
from dataclasses import dataclass
from typing import FrozenSet, Optional

from fastapi import Depends, HTTPException, Request, Security, status
from fastapi.security import APIKeyHeader
from sqlalchemy.orm import Session

from . import config, mfa, models
from .audit import record_audit_event
from .admin_keys import split_key, verify_secret
from .client_ip import client_ip
from .csrf import verify_csrf
from .database import get_db
from .roles import READ_ONLY_PERMISSIONS, SUPER_ADMIN, SUPPORT_ADMIN, role_has_permission
from .sessions import SESSION_COOKIE_NAME, resolve_session

AUTH_SUPERADMIN_KEY = "superadmin_key"
AUTH_API_KEY = "api_key"
AUTH_SESSION = "session"

logger = logging.getLogger(__name__)

_api_key_header = APIKeyHeader(name="X-Admin-API-Key", auto_error=False)


def _matches_configured_key(api_key: str) -> bool:
    """
    True if api_key matches the current platform superadmin key or, if
    one is configured, the previous key still being honoured during
    rotation. Both comparisons are constant-time; which one matched (if
    either) is never surfaced anywhere.
    """
    if secrets.compare_digest(api_key, config.ADMIN_API_KEY):
        return True
    if config.ADMIN_API_KEY_PREVIOUS and secrets.compare_digest(
        api_key, config.ADMIN_API_KEY_PREVIOUS
    ):
        return True
    return False


@dataclass(frozen=True)
class AdminIdentity:
    """Who is making this admin request. `allowed_restaurant_ids` is
    None for a superadmin (meaning "every restaurant"), otherwise the
    concrete set of restaurant_ids this admin_user is scoped to.

    `restaurant_roles` holds (restaurant_id, role) pairs from the
    caller's own AdminRestaurantAccess rows — always resolved server-side
    from the database, never from anything the request supplies.
    `platform_role` is only ever set for a session-authenticated user."""

    is_superadmin: bool
    admin_user_id: Optional[int] = None
    label: Optional[str] = None
    allowed_restaurant_ids: Optional[FrozenSet[int]] = None
    restaurant_roles: tuple = ()
    platform_role: Optional[str] = None
    auth_method: str = AUTH_SUPERADMIN_KEY
    session_db_id: Optional[int] = None
    # Receptionist Task 19: a platform admin's session that has not passed MFA
    # yet. It carries NO privileges -- it can only enroll/verify MFA, list its
    # own sessions or sign out (app/routers/mfa.py).
    mfa_pending: bool = False

    @property
    def is_platform_support(self) -> bool:
        return self.platform_role == SUPPORT_ADMIN

    def may_access(self, restaurant_id: int) -> bool:
        return self.is_superadmin or self.is_platform_support or (
            self.allowed_restaurant_ids is not None
            and restaurant_id in self.allowed_restaurant_ids
        )

    def role_for(self, restaurant_id: int) -> Optional[str]:
        for rid, role in self.restaurant_roles:
            if rid == restaurant_id:
                return role
        return None

    def has_permission(self, restaurant_id: int, permission: str) -> bool:
        if self.is_superadmin:
            return True
        if self.is_platform_support:
            return permission in READ_ONLY_PERMISSIONS
        role = self.role_for(restaurant_id)
        return role is not None and role_has_permission(role, permission)


def _restaurant_roles(admin_user: models.AdminUser) -> tuple:
    return tuple(sorted((a.restaurant_id, a.role) for a in admin_user.restaurant_access))


def _unauthorized() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Missing or invalid admin API key. Include a valid key in "
               "the 'X-Admin-API-Key' header, or sign in.",
        headers={"WWW-Authenticate": "X-Admin-API-Key"},
    )


def _resolve_scoped_admin(db: Session, api_key: str) -> Optional[AdminIdentity]:
    """Looks up a restaurant-scoped admin key. Returns None (never
    raises) if the key doesn't match the scoped-key shape, doesn't
    exist, is inactive, or the secret is wrong — the caller treats all
    of those identically, as "not a valid key"."""
    split = split_key(api_key)
    if split is None:
        return None
    key_id, secret = split

    admin_user = (
        db.query(models.AdminUser)
        .filter(models.AdminUser.key_id == key_id)
        .first()
    )
    if not admin_user or not admin_user.is_active:
        return None
    if not verify_secret(secret, admin_user.key_hash):
        return None

    allowed = frozenset(
        access.restaurant_id for access in admin_user.restaurant_access
    )
    return AdminIdentity(
        is_superadmin=False,
        admin_user_id=admin_user.id,
        label=admin_user.label,
        allowed_restaurant_ids=allowed,
        restaurant_roles=_restaurant_roles(admin_user),
        auth_method=AUTH_API_KEY,
    )


def _identity_for_session(session_row: models.AdminSession, admin_user: models.AdminUser) -> AdminIdentity:
    platform_role = admin_user.platform_role if admin_user.platform_role in (SUPER_ADMIN, SUPPORT_ADMIN) else None
    if platform_role is not None and session_row.mfa_verified_at is None:
        # Password only: nothing until MFA (app/mfa.py) -- not the platform
        # role, and not any restaurant grant the account may also hold.
        return AdminIdentity(is_superadmin=False, admin_user_id=admin_user.id, label=admin_user.label,
                             allowed_restaurant_ids=frozenset(), restaurant_roles=(), platform_role=None,
                             auth_method=AUTH_SESSION, session_db_id=session_row.id, mfa_pending=True)
    is_superadmin = platform_role == SUPER_ADMIN
    return AdminIdentity(
        is_superadmin=is_superadmin,
        admin_user_id=admin_user.id,
        label=admin_user.label,
        allowed_restaurant_ids=None if is_superadmin else frozenset(
            access.restaurant_id for access in admin_user.restaurant_access
        ),
        restaurant_roles=_restaurant_roles(admin_user),
        platform_role=platform_role,
        auth_method=AUTH_SESSION,
        session_db_id=session_row.id,
    )


def resolve_session_identity(request: Request, db: Session) -> Optional[AdminIdentity]:
    """The session-cookie half of get_current_admin, without CSRF or a
    401 — for endpoints (logout) that must tolerate an absent session."""
    resolved = resolve_session(db, request.cookies.get(SESSION_COOKIE_NAME))
    if resolved is None:
        return None
    session_row, admin_user = resolved
    if admin_user.platform_role in (SUPER_ADMIN, SUPPORT_ADMIN) and mfa.pending_session_expired(session_row):
        return None                              # MFA not completed in time: sign in again
    return _identity_for_session(session_row, admin_user)


def get_current_admin(
    request: Request,
    api_key: str = Security(_api_key_header),
    db: Session = Depends(get_db),
) -> AdminIdentity:
    """FastAPI dependency: resolves and returns the calling admin's
    identity, or raises 401 if no valid credential was supplied. Use this
    in place of the old verify_admin_key wherever a handler needs to know
    *who* is calling, then pass the result to
    app.authz.require_restaurant_access to check *what* they may touch.

    An X-Admin-API-Key header, when present, is authoritative: a wrong
    key is a 401 even if a valid session cookie is also present. Only
    with no header is the session cookie consulted; state-changing
    requests on that path additionally require a valid CSRF token (403)."""
    if api_key:
        if _matches_configured_key(api_key):
            if not config.STATIC_ADMIN_KEY_ALLOWED:
                # Receptionist Task 19: in staging/production the shared key is
                # not a sign-in -- super admins use password + MFA. Rejected
                # exactly like a wrong key, so it reveals nothing.
                logger.warning("Static admin key refused: APP_ENV=%s requires individual MFA sign-in "
                               "(client=%s path=%s)", config.APP_ENV, client_ip(request), request.url.path)
                raise _unauthorized()
            if config.IS_DEPLOYED_ENV:
                logger.warning("BREAK-GLASS: static admin key used (client=%s path=%s)",
                               client_ip(request), request.url.path)
                record_audit_event(db, "auth.break_glass_key_used", actor_type=AUTH_SUPERADMIN_KEY,
                                   details={"path": request.url.path[:200]})
                db.commit()
            return AdminIdentity(is_superadmin=True, auth_method=AUTH_SUPERADMIN_KEY)
        scoped_identity = _resolve_scoped_admin(db, api_key)
        if scoped_identity is not None:
            return scoped_identity
    else:
        session_identity = resolve_session_identity(request, db)
        if session_identity is not None:
            verify_csrf(request)
            return session_identity

    # Log the fact of a rejected attempt (client + path) as a
    # security-relevant event — never the submitted key value itself.
    client = client_ip(request)
    logger.warning(
        "Admin authentication failed (client=%s path=%s)",
        client,
        request.url.path,
    )
    raise _unauthorized()


def verify_admin_key(
    current_admin: AdminIdentity = Depends(get_current_admin),
) -> None:
    """Back-compat shim for the pre-Stage-3-Step-3 dependency shape
    (auth only, no identity needed). Not used by any current router —
    kept only in case anything external still imports it."""
    return None


def require_superadmin(
    current_admin: AdminIdentity = Depends(get_current_admin),
) -> AdminIdentity:
    """FastAPI dependency: raises 403 unless the caller is the platform
    superadmin. Used to protect the platform-admin endpoints (creating
    restaurants and admin users) — a restaurant-scoped admin key, no
    matter how many restaurants it's scoped to, is never sufficient."""
    if not current_admin.is_superadmin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This operation requires the platform superadmin key.",
        )
    return current_admin


def require_platform_access(
    request: Request,
    current_admin: AdminIdentity = Depends(get_current_admin),
) -> AdminIdentity:
    """Router-level guard for /admin/platform/*: a super admin may do
    anything; a support admin may only use safe (read-only) methods;
    every restaurant user — whatever their role — gets 403. Checking the
    HTTP method here, once, means a newly added write route on the
    platform router can never accidentally become reachable by a
    support admin."""
    if current_admin.is_superadmin:
        return current_admin
    if current_admin.is_platform_support and request.method in ("GET", "HEAD"):
        return current_admin
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="This operation requires the platform superadmin key.",
    )
