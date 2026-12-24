"""
Owner/staff authentication (Phase 1): login, logout, logout-all, CSRF
token retrieval, and password reset.

Responses never reveal whether an email has an account: login failures
are one generic 401 (with equalized Argon2 work for unknown emails), and
password-reset requests always return the same 202 — the email itself is
sent in a background task so response timing doesn't differ either.

Unauthenticated POSTs here (login, reset request/confirm) require a
trusted Origin when a browser sends one (app/csrf.py:
require_trusted_origin) and accept JSON bodies only. Authenticated POSTs
(logout, logout-all) require the CSRF token.

Raw passwords, tokens, session credentials and email addresses are never
logged and never written to the audit trail.
"""

import logging

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Response, status
from sqlalchemy import update
from sqlalchemy.orm import Session

from .. import mfa, config, email_client, models, schemas
from ..audit import ACTOR_ANONYMOUS, record_audit_event
from ..auth import AUTH_SESSION, AdminIdentity, get_current_admin, resolve_session_identity
from ..csrf import require_trusted_origin, verify_csrf
from ..database import get_db
from ..login_protection import (
    ensure_sign_in_allowed, record_sign_in_failure, remember_device, revoke_trusted_devices,
)
from ..password_hashing import (
    burn_equivalent_verify_time, hash_password, needs_rehash, password_policy_error, verify_password,
)
from ..rate_limit import (
    password_reset_email_rate_limiter, password_reset_ip_rate_limiter, token_submit_failures,
)
from ..sessions import (
    CSRF_COOKIE_NAME, SESSION_MAX_AGE_SECONDS, clear_auth_cookies, create_session, mark_no_store, new_csrf_token,
    revoke_all_sessions, revoke_session, set_auth_cookies,
)
from ..signup_tokens import PASSWORD_RESET_TTL, atomic_consume, generate_token, hash_token, normalize_presented_token, utcnow

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/auth", tags=["Authentication"])

_INVALID_LOGIN = HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid email or password.")
_INVALID_RESET_LINK = HTTPException(
    status_code=status.HTTP_400_BAD_REQUEST, detail="This password reset link is invalid or has expired."
)
_RESET_REQUESTED_MESSAGE = (
    "If an account exists for that email, a password reset link has been sent. It expires in 30 minutes."
)


def normalize_email(email: str) -> str:
    return email.strip().lower()


def start_authenticated_session(
    db: Session, user: models.AdminUser, request: Request, response: Response, *, mfa_verified: bool = False
) -> schemas.AuthSessionOut:
    """Creates a revocable AdminSession, sets the session + CSRF cookies on
    `response`, and returns the body the frontend needs (including the
    CSRF token, which frontend JavaScript cannot read from the API host's
    host-only cookie). Caller commits."""
    cookie_value, row = create_session(db, user, request.headers.get("user-agent"))
    needs_mfa = mfa.mfa_required(user)
    if needs_mfa and mfa_verified:
        row.mfa_verified_at = utcnow()
    csrf_token = new_csrf_token()
    set_auth_cookies(response, cookie_value, csrf_token)
    mark_no_store(response)
    # A session still waiting for MFA confers no access, so it lists none.
    access = [] if (needs_mfa and not mfa_verified) else sorted((a.restaurant_id, a.role)
                                                                for a in user.restaurant_access)
    return schemas.AuthSessionOut(
        csrf_token=csrf_token,
        restaurant_ids=[rid for rid, _ in access],
        restaurant_access=[schemas.RestaurantAccessOut(restaurant_id=rid, role=role) for rid, role in access],
        platform_role=user.platform_role,
        mfa=("not_required" if not needs_mfa else "verified" if mfa_verified
             else "verify" if mfa.is_enrolled(db, user.id) else "enroll"),
    )


@router.post(
    "/login",
    response_model=schemas.AuthSessionOut,
    # The per-IP limiter is applied inside ensure_sign_in_allowed, AFTER the
    # trusted-device check, so it cannot be used to lock an owner out.
    dependencies=[Depends(require_trusted_origin)],
)
def login(data: schemas.LoginRequest, request: Request, response: Response, db: Session = Depends(get_db)):
    email = normalize_email(data.email)
    user = db.query(models.AdminUser).filter(models.AdminUser.email == email).first()
    # Failed attempts only, per (email, IP) and per email; a browser with a
    # trusted-device cookie for this account is exempt (review fix M1).
    device = ensure_sign_in_allowed(db, request, email, user, captcha_token=data.captcha_token)

    if user is None or not user.is_active or not user.password_hash:
        burn_equivalent_verify_time()
        record_sign_in_failure(request, email, device)
        record_audit_event(
            db, "auth.login_failed", actor_type=ACTOR_ANONYMOUS,
            actor_admin_user_id=user.id if user is not None else None,
        )
        db.commit()
        raise _INVALID_LOGIN

    if not verify_password(data.password, user.password_hash):
        record_sign_in_failure(request, email, device)
        record_audit_event(db, "auth.login_failed", actor_type=ACTOR_ANONYMOUS, actor_admin_user_id=user.id)
        db.commit()
        raise _INVALID_LOGIN

    if needs_rehash(user.password_hash):
        user.password_hash = hash_password(data.password)

    body = start_authenticated_session(db, user, request, response)
    remember_device(db, response, user, device)
    record_audit_event(db, "auth.login_succeeded", actor_type=AUTH_SESSION, actor_admin_user_id=user.id)
    db.commit()
    logger.info("Login succeeded (admin_user_id=%s)", user.id)
    return body


@router.post("/logout", response_model=schemas.GenericMessageOut)
def logout(request: Request, response: Response, db: Session = Depends(get_db)):
    """Revokes THIS session server-side (if it is still valid), then
    clears the cookies. With no valid session there is nothing to revoke
    and nothing to protect, so only the cookies are cleared."""
    identity = resolve_session_identity(request, db)
    if identity is not None:
        verify_csrf(request)
        revoke_session(db, identity.session_db_id)
        record_audit_event(db, "auth.logout", actor=identity)
        db.commit()
    clear_auth_cookies(response)
    return {"message": "Signed out."}


@router.post("/logout-all", response_model=schemas.GenericMessageOut)
def logout_all(
    response: Response,
    db: Session = Depends(get_db),
    current_admin: AdminIdentity = Depends(get_current_admin),
):
    """Revokes EVERY session of the signed-in user, on every device.
    Requires a session (get_current_admin has already enforced CSRF)."""
    if current_admin.auth_method != AUTH_SESSION:
        raise HTTPException(status_code=400, detail="Logout from all sessions requires a signed-in session.")
    revoked = revoke_all_sessions(db, current_admin.admin_user_id)
    revoke_trusted_devices(db, current_admin.admin_user_id)
    record_audit_event(db, "auth.logout_all", actor=current_admin, details={"sessions_revoked": revoked})
    db.commit()
    clear_auth_cookies(response)
    return {"message": "Signed out of all sessions."}


def _require_session(current_admin: AdminIdentity) -> None:
    if current_admin.auth_method != AUTH_SESSION:
        raise HTTPException(status_code=400, detail="This action requires a signed-in session.")


def _active_sessions_query(db: Session, user: models.AdminUser):
    now = utcnow()
    query = db.query(models.AdminSession).filter(
        models.AdminSession.admin_user_id == user.id,
        models.AdminSession.revoked_at.is_(None),
        models.AdminSession.expires_at > now,
    )
    if user.password_updated_at is not None:  # older sessions are already invalid
        query = query.filter(models.AdminSession.created_at >= user.password_updated_at)
    return query


@router.get("/sessions", response_model=schemas.SessionListOut)
def list_sessions(
    response: Response,
    db: Session = Depends(get_db),
    current_admin: AdminIdentity = Depends(get_current_admin),
):
    """Hardening Batch 2 (B2-6): the caller's OWN active sessions only —
    the query is scoped to their admin_user_id, never a request value."""
    _require_session(current_admin)
    mark_no_store(response)
    user = db.query(models.AdminUser).filter(models.AdminUser.id == current_admin.admin_user_id).one()
    rows = _active_sessions_query(db, user).order_by(models.AdminSession.created_at.desc()).all()
    return {"sessions": [
        schemas.SessionOut(id=r.id, created_at=r.created_at, last_seen_at=r.last_seen_at, expires_at=r.expires_at,
                           user_agent=r.user_agent, current=r.id == current_admin.session_db_id)
        for r in rows
    ]}


@router.post("/sessions/{session_row_id}/revoke", response_model=schemas.GenericMessageOut)
def revoke_own_session(
    session_row_id: int,
    response: Response,
    db: Session = Depends(get_db),
    current_admin: AdminIdentity = Depends(get_current_admin),
):
    """Revokes ONE of the caller's own sessions (B2-6). Another user's
    session, or one that doesn't exist, is the same 404 — nothing is
    revealed and nothing is changed. CSRF is enforced by get_current_admin."""
    _require_session(current_admin)
    row = (
        db.query(models.AdminSession)
        .filter(models.AdminSession.id == session_row_id,
                models.AdminSession.admin_user_id == current_admin.admin_user_id,
                models.AdminSession.revoked_at.is_(None))
        .first()
    )
    if row is None:
        raise HTTPException(status_code=404, detail="Session not found.")
    revoke_session(db, row.id)
    current = row.id == current_admin.session_db_id
    record_audit_event(db, "auth.session_revoked", actor=current_admin,
                       details={"session_row_id": row.id, "current": current})
    db.commit()
    if current:
        clear_auth_cookies(response)
    return {"message": "Session signed out."}


@router.post("/change-password", response_model=schemas.AuthSessionOut)
def change_password(
    data: schemas.PasswordChangeRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
    current_admin: AdminIdentity = Depends(get_current_admin),
):
    """Hardening Batch 2 (B2-6). Requires a signed-in session (CSRF checked
    by get_current_admin) AND the current password — a stolen session alone
    cannot change it, and wrong guesses count against the same failed
    sign-in limits as the login form. On success, exactly like a password
    reset: every session and trusted device of the account is revoked
    (password_updated_at also invalidates any session created before it);
    this browser then gets a brand-new session and CSRF token."""
    _require_session(current_admin)
    if current_admin.mfa_pending:
        raise HTTPException(status_code=403, detail="Complete MFA before changing your password.")
    mark_no_store(response)
    user = db.query(models.AdminUser).filter(models.AdminUser.id == current_admin.admin_user_id).one()
    device = ensure_sign_in_allowed(db, request, user.email, user)
    if not verify_password(data.current_password, user.password_hash):
        record_sign_in_failure(request, user.email, device)
        record_audit_event(db, "auth.password_change_failed", actor=current_admin)
        db.commit()
        raise HTTPException(status_code=400, detail="Your current password is incorrect.")
    policy_error = password_policy_error(data.new_password)
    if policy_error:
        raise HTTPException(status_code=422, detail=policy_error)
    if verify_password(data.new_password, user.password_hash):
        raise HTTPException(status_code=422, detail="Choose a password different from your current one.")

    user.password_hash = hash_password(data.new_password)
    user.password_updated_at = utcnow()
    revoked = revoke_all_sessions(db, user.id)
    revoke_trusted_devices(db, user.id)
    if device is not None:
        db.expunge(device)  # bulk-deleted above; never reuse the stale object
    # The browser already passed MFA in this session, so its replacement keeps that.
    body = start_authenticated_session(db, user, request, response, mfa_verified=True)
    remember_device(db, response, user, None)
    record_audit_event(db, "auth.password_changed", actor=current_admin, details={"sessions_revoked": revoked})
    db.commit()
    logger.info("Password changed (admin_user_id=%s sessions_revoked=%s)", user.id, revoked)
    return body


@router.get("/csrf", response_model=schemas.CsrfTokenOut)
def get_csrf_token(request: Request, response: Response, db: Session = Depends(get_db)):
    """Lets a reloaded page re-obtain the CSRF token for its existing
    session. Only allowed origins can read this response (credentialed
    CORS), so it never hands the token to a third-party site."""
    if resolve_session_identity(request, db) is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not signed in.")
    mark_no_store(response)
    csrf_token = request.cookies.get(CSRF_COOKIE_NAME)
    if not csrf_token:
        csrf_token = new_csrf_token()
        response.set_cookie(
            CSRF_COOKIE_NAME, csrf_token, max_age=SESSION_MAX_AGE_SECONDS,
            path="/", secure=True, httponly=False, samesite="lax",
        )
    return {"csrf_token": csrf_token}


def _send_password_reset_email(email: str, token: str, admin_user_id: int) -> None:
    if not config.FRONTEND_BASE_URL:
        logger.warning("Password reset email not sent: FRONTEND_BASE_URL not set (admin_user_id=%s)", admin_user_id)
        return
    try:
        email_client.send_password_reset_email(
            to_email=email,
            reset_url=f"{config.FRONTEND_BASE_URL}/reset-password.html#token={token}",
            admin_user_id=admin_user_id,
        )
    except email_client.EmailSendError:
        pass  # already logged (operational facts only) by email_client


@router.post(
    "/request-password-reset",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=schemas.GenericMessageOut,
    dependencies=[Depends(password_reset_ip_rate_limiter), Depends(require_trusted_origin)],
)
def request_password_reset(
    data: schemas.EmailOnlyRequest,
    request: Request,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
):
    email = normalize_email(data.email)
    password_reset_email_rate_limiter.check(f"reset:{email}", path=request.url.path)

    user = db.query(models.AdminUser).filter(models.AdminUser.email == email).first()
    if user is not None and user.is_active and user.password_hash:
        now = utcnow()
        # At most one live reset link per user: supersede earlier ones.
        db.execute(
            update(models.PasswordResetToken)
            .where(
                models.PasswordResetToken.admin_user_id == user.id,
                models.PasswordResetToken.consumed_at.is_(None),
            )
            .values(consumed_at=now)
            .execution_options(synchronize_session=False)
        )
        token, token_hash = generate_token()
        db.add(models.PasswordResetToken(
            admin_user_id=user.id, token_hash=token_hash, expires_at=now + PASSWORD_RESET_TTL,
        ))
        record_audit_event(db, "auth.password_reset_requested", actor_type=ACTOR_ANONYMOUS, actor_admin_user_id=user.id)
        db.commit()
        background_tasks.add_task(_send_password_reset_email, email, token, user.id)
    return {"message": _RESET_REQUESTED_MESSAGE}


@router.post(
    "/reset-password",
    response_model=schemas.GenericMessageOut,
    dependencies=[Depends(token_submit_failures), Depends(require_trusted_origin)],
)
def reset_password(data: schemas.PasswordResetConfirm, response: Response, db: Session = Depends(get_db)):
    policy_error = password_policy_error(data.new_password)
    if policy_error:
        raise HTTPException(status_code=422, detail=policy_error)

    token = normalize_presented_token(data.token)
    if token is None:
        raise _INVALID_RESET_LINK
    row = (
        db.query(models.PasswordResetToken)
        .filter(models.PasswordResetToken.token_hash == hash_token(token))
        .first()
    )
    if row is None:
        raise _INVALID_RESET_LINK
    now = utcnow()
    if not atomic_consume(
        db, models.PasswordResetToken, row.id, "consumed_at", models.PasswordResetToken.expires_at > now
    ):
        db.rollback()
        raise _INVALID_RESET_LINK

    user = db.query(models.AdminUser).filter(models.AdminUser.id == row.admin_user_id).first()
    if user is None or not user.is_active:
        db.rollback()
        raise _INVALID_RESET_LINK

    user.password_hash = hash_password(data.new_password)
    user.password_updated_at = now
    revoked = revoke_all_sessions(db, user.id)
    revoke_trusted_devices(db, user.id)
    record_audit_event(
        db, "auth.password_reset_completed", actor_type=ACTOR_ANONYMOUS, actor_admin_user_id=user.id,
        details={"sessions_revoked": revoked},
    )
    db.commit()
    clear_auth_cookies(response)
    logger.info("Password reset completed (admin_user_id=%s sessions_revoked=%s)", user.id, revoked)
    return {"message": "Your password has been updated and every session was signed out. Please sign in."}
