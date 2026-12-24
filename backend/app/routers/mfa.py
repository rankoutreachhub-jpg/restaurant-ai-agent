"""
MFA endpoints for platform administrators (Receptionist Task 19; rules and
storage in app/mfa.py).

All require a signed-in SESSION (a pending one counts) and, being POSTs,
the session's CSRF token (enforced by get_current_admin). Restaurant users
get 403: MFA is required for, and offered to, platform admins only.

  GET  /auth/mfa/status                  required / enrolled / verified
  POST /auth/mfa/enroll/start            new secret + otpauth URI (not yet active)
  POST /auth/mfa/enroll/confirm          first valid code: enables MFA, returns
                                         recovery codes (once) and a NEW session
  POST /auth/mfa/verify                  TOTP or recovery code: a NEW session
                                         with platform privileges
  POST /auth/mfa/recovery-codes          fresh codes (needs a verified session
                                         AND a current TOTP code)

Elevation always issues a new session id and CSRF token and revokes the
pending session. Failures count towards the per-user lockout and the per-IP
limiter. Audit events record outcomes only — never codes or secrets.
"""

import logging

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy.orm import Session

from .. import mfa, models, schemas
from ..audit import record_audit_event
from ..auth import AUTH_SESSION, AdminIdentity, get_current_admin
from ..database import get_db
from ..rate_limit import mfa_ip_rate_limiter
from ..sessions import mark_no_store, revoke_session
from .auth_login import start_authenticated_session

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/auth/mfa", tags=["Authentication"])


def _platform_user(db: Session, current_admin: AdminIdentity) -> models.AdminUser:
    if current_admin.auth_method != AUTH_SESSION:
        raise HTTPException(status_code=400, detail="MFA needs a signed-in session.")
    user = db.get(models.AdminUser, current_admin.admin_user_id)
    if user is None or not mfa.mfa_required(user):
        raise HTTPException(status_code=403, detail="MFA is required for, and available to, platform admins only.")
    return user


def _fail(db: Session, user: models.AdminUser, error: mfa.MfaError, action: str):
    record_audit_event(db, action, actor_type=AUTH_SESSION, actor_admin_user_id=user.id,
                       details={"status": error.status_code})
    db.commit()
    raise HTTPException(status_code=error.status_code, detail=str(error))


def _elevate(db: Session, request: Request, response: Response, user: models.AdminUser,
             current_admin: AdminIdentity) -> schemas.AuthSessionOut:
    revoke_session(db, current_admin.session_db_id)
    return start_authenticated_session(db, user, request, response, mfa_verified=True)


@router.get("/status", response_model=schemas.MfaStatusOut)
def status(response: Response, db: Session = Depends(get_db),
           current_admin: AdminIdentity = Depends(get_current_admin)):
    mark_no_store(response)
    if current_admin.auth_method != AUTH_SESSION:
        return schemas.MfaStatusOut(required=False, enrolled=False, verified=False)
    user = db.get(models.AdminUser, current_admin.admin_user_id)
    required = mfa.mfa_required(user)
    enrolled = required and mfa.is_enrolled(db, user.id)
    return schemas.MfaStatusOut(
        required=required, enrolled=enrolled, verified=required and not current_admin.mfa_pending,
        recovery_codes_remaining=mfa.recovery_codes_remaining(db, user.id) if enrolled else None)


@router.post("/enroll/start", response_model=schemas.MfaEnrollStartOut)
def enroll_start(response: Response, db: Session = Depends(get_db),
                 current_admin: AdminIdentity = Depends(get_current_admin)):
    user = _platform_user(db, current_admin)
    mark_no_store(response)
    try:
        started = mfa.start_enrollment(db, user)
    except mfa.MfaError as error:
        raise HTTPException(status_code=error.status_code, detail=str(error))
    record_audit_event(db, "auth.mfa_enrollment_started", actor_type=AUTH_SESSION, actor_admin_user_id=user.id)
    db.commit()
    return started


@router.post("/enroll/confirm", response_model=schemas.MfaEnrolledOut,
             dependencies=[Depends(mfa_ip_rate_limiter)])
def enroll_confirm(data: schemas.MfaCodeIn, request: Request, response: Response, db: Session = Depends(get_db),
                   current_admin: AdminIdentity = Depends(get_current_admin)):
    user = _platform_user(db, current_admin)
    try:
        codes = mfa.confirm_enrollment(db, user, data.code)
    except mfa.MfaError as error:
        _fail(db, user, error, "auth.mfa_enrollment_failed")
    body = _elevate(db, request, response, user, current_admin)
    record_audit_event(db, "auth.mfa_enrolled", actor_type=AUTH_SESSION, actor_admin_user_id=user.id)
    db.commit()
    logger.info("MFA enrolled (admin_user_id=%s)", user.id)
    return schemas.MfaEnrolledOut(**body.model_dump(), recovery_codes=codes)


@router.post("/verify", response_model=schemas.AuthSessionOut, dependencies=[Depends(mfa_ip_rate_limiter)])
def verify(data: schemas.MfaVerifyIn, request: Request, response: Response, db: Session = Depends(get_db),
           current_admin: AdminIdentity = Depends(get_current_admin)):
    user = _platform_user(db, current_admin)
    if not current_admin.mfa_pending:
        raise HTTPException(status_code=409, detail="This session has already passed MFA.")
    try:
        method = mfa.verify(db, user, code=data.code, recovery_code=data.recovery_code)
    except mfa.MfaError as error:
        _fail(db, user, error, "auth.mfa_failed")
    body = _elevate(db, request, response, user, current_admin)
    record_audit_event(db, "auth.mfa_verified", actor_type=AUTH_SESSION, actor_admin_user_id=user.id,
                       details={"method": method,
                                "recovery_codes_remaining": mfa.recovery_codes_remaining(db, user.id)})
    db.commit()
    logger.info("MFA verified (admin_user_id=%s method=%s)", user.id, method)
    return body


@router.post("/recovery-codes", response_model=schemas.MfaRecoveryCodesOut,
             dependencies=[Depends(mfa_ip_rate_limiter)])
def regenerate_recovery_codes(data: schemas.MfaCodeIn, response: Response, db: Session = Depends(get_db),
                              current_admin: AdminIdentity = Depends(get_current_admin)):
    user = _platform_user(db, current_admin)
    if current_admin.mfa_pending:
        raise HTTPException(status_code=403, detail="Complete MFA first.")
    mark_no_store(response)
    try:
        mfa.verify(db, user, code=data.code)           # a current TOTP, never a recovery code
    except mfa.MfaError as error:
        _fail(db, user, error, "auth.mfa_failed")
    codes = mfa.new_recovery_codes(db, user.id)
    record_audit_event(db, "auth.mfa_recovery_codes_regenerated", actor_type=AUTH_SESSION,
                       actor_admin_user_id=user.id)
    db.commit()
    return {"recovery_codes": codes}
