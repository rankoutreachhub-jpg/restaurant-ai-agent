"""
Self-service restaurant signup and activation (Jantar AI Phase 1).

Lifecycle:
  1. POST /signup/restaurants — creates an inert pending Restaurant +
     Subscription(status="pending") + inactive WidgetConfig +
     PendingSignup, and emails a verification link. Duplicate unverified
     attempts for the same email are deduplicated (the existing attempt
     gets a fresh link; no second restaurant is created). Always the same
     202 response — never reveals whether the email is known.
  2. POST /signup/verify-email/confirm — explicit user action; atomically
     consumes the verification token and returns a short-lived
     continuation token for the plan-confirmation page.
  3. POST /signup/{restaurant_id}/start-checkout — after the owner
     confirms the plan; returns a signed Paddle checkout_token (the same
     mechanism the authenticated dashboard uses) and the plan's price id.
  4. Paddle's verified webhook activates the subscription and queues the
     activation email in the same transaction (app/paddle_webhooks.py,
     app/account_provisioning.py).
  5. POST /signup/activate — explicit user action; atomically consumes
     the activation token, creates the owner's login (or, for an email
     that already has one, requires that account's EXISTING password and
     links the new restaurant to it), and starts a session.

Tokens: emailed links carry the token in the URL FRAGMENT of a frontend
page (never sent to any server); the page POSTs it in a JSON body after
an explicit click. GET requests here never consume anything: the two GET
validators accept the token only in an X-Signup-Token header and reject
a `token` query parameter outright, so no one can build a link that puts
a token into a URL the backend would log.

A pending restaurant has no AdminUser/AdminRestaurantAccess until
activation, so no admin API can reach it, and its "pending" subscription
is outside ACTIVE_SERVICE_STATUSES, so every paid AI service is blocked
by the existing enforcement.
"""

import logging
from datetime import timedelta
from typing import Optional

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Response, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import config, email_client, models, schemas
from ..account_provisioning import attempt_activation_send_in_new_session, request_activation_resend
from ..admin_keys import generate_key
from ..audit import ACTOR_ANONYMOUS, record_audit_event
from ..auth import AUTH_SESSION
from ..csrf import require_trusted_origin
from ..client_ip import client_ip
from ..database import get_db
from ..login_protection import ensure_sign_in_allowed, record_sign_in_failure, remember_device
from ..paddle_checkout_tokens import issue_checkout_token
from ..paddle_webhooks import PADDLE_PRICE_ID_TO_PLAN_CODE
from ..password_hashing import hash_password, password_policy_error, verify_password
from ..plans import PLAN_CODES, PLAN_LIMITS
from ..rate_limit import (
    signup_email_rate_limiter, signup_ip_rate_limiter, token_submit_failures,
)
from ..roles import OWNER
from ..signup_abuse import captcha_enabled, captcha_passes, enforce_global_email_budget
from ..signup_tokens import (
    EMAIL_VERIFICATION_TTL, atomic_consume, generate_token, hash_token, normalize_presented_token, utcnow,
)
from ..subscriptions import PENDING_STATUS, create_subscription_for_restaurant
from ..widget_keys import generate_widget_key
from .auth_login import normalize_email, start_authenticated_session

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/signup", tags=["Signup"])

CHECKOUT_ACCESS_TTL = timedelta(hours=24)
CHECKOUT_ENVIRONMENT_MISMATCH = "checkout_environment_mismatch"
PLAN_CODE_TO_PADDLE_PRICE_ID = {plan: price for price, plan in PADDLE_PRICE_ID_TO_PLAN_CODE.items()}
# Empty only when the Paddle configuration is invalid, in which case
# validate_config() has already refused to start the server.
assert not PLAN_CODE_TO_PADDLE_PRICE_ID or set(PLAN_CODE_TO_PADDLE_PRICE_ID) == set(PLAN_CODES)

_SIGNUP_ACCEPTED = (
    "Thanks! If this email address can receive mail, a verification link is on its way. "
    "It expires in 24 hours."
)
_RESEND_ACCEPTED = "If there is a signup waiting for this email address, a new link is on its way."
_INVALID_LINK = HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="This link is invalid or has expired.")
_INVALID_SIGNUP_SESSION = HTTPException(
    status_code=status.HTTP_400_BAD_REQUEST,
    detail="This signup session is invalid or has expired. Please start again from the verification email.",
)
_ACTIVE_STATUSES = ("active", "trialing")


def _reject_query_token(request: Request) -> None:
    if "token" in request.query_params:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Tokens must never be sent in a URL. Send it in the X-Signup-Token header instead.",
        )


def _send_verification_email(email: str, token: str, pending_signup_id: int) -> None:
    if not config.FRONTEND_BASE_URL:
        logger.warning("Verification email not sent: FRONTEND_BASE_URL not set (pending_signup_id=%s)", pending_signup_id)
        return
    try:
        email_client.send_signup_verification_email(
            to_email=email,
            verify_url=f"{config.FRONTEND_BASE_URL}/verify-email.html#token={token}",
            pending_signup_id=pending_signup_id,
        )
    except email_client.EmailSendError:
        pass  # already logged (operational facts only) by email_client


def _refresh_verification(row: models.PendingSignup, now) -> str:
    token, token_hash = generate_token()
    row.email_verification_token_hash = token_hash
    row.email_verification_expires_at = now + EMAIL_VERIFICATION_TTL
    return token


def _create_pending_signup(db: Session, data: schemas.SignupCreate, email: str, now) -> tuple[models.PendingSignup, str]:
    restaurant = models.Restaurant(
        name=data.restaurant_name.strip(),
        address=(data.address or "").strip(),
        phone=(data.phone or "").strip(),
        # The PUBLIC contact address, never the owner's sign-in email
        # (review fix M4). Empty until the owner provides one; onboarding
        # status flags it as missing.
        email=(data.contact_email or "").strip().lower(),
    )
    db.add(restaurant)
    db.flush()
    create_subscription_for_restaurant(db, restaurant, commit=False, status=PENDING_STATUS, plan_code=data.plan_code)
    db.add(models.WidgetConfig(restaurant_id=restaurant.id, widget_key=generate_widget_key(), is_active=False))
    token, token_hash = generate_token()
    row = models.PendingSignup(
        restaurant_id=restaurant.id,
        owner_email=email,
        email_verification_token_hash=token_hash,
        email_verification_expires_at=now + EMAIL_VERIFICATION_TTL,
        created_at=now,
    )
    db.add(row)
    db.flush()
    return row, token


def _open_unverified_signup(db: Session, email: str) -> Optional[models.PendingSignup]:
    return (
        db.query(models.PendingSignup)
        .filter(models.PendingSignup.owner_email == email, models.PendingSignup.email_verified_at.is_(None))
        .first()
    )


@router.post(
    "/restaurants",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=schemas.GenericMessageOut,
    dependencies=[Depends(require_trusted_origin)],
)
def create_signup(
    data: schemas.SignupCreate,
    request: Request,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
):
    ip = client_ip(request)
    if captcha_enabled():
        # Hardening Batch 2 (B2-1): with Turnstile on, EVERY signup must pass
        # the challenge, which replaces the per-IP limit — behind a proxy that
        # limit is one bucket shared by every visitor, so any script could
        # block all real signups. Per-email limits and the global email
        # budget below still bound how many emails can be sent.
        if not captcha_passes(data.captcha_token, ip):
            raise HTTPException(status_code=400, detail="Please complete the verification challenge and try again.")
    else:
        signup_ip_rate_limiter.check(ip, path=request.url.path, log_key=ip)
    if data.website:
        # Honeypot (review fix M3): only bots fill this hidden field. Same
        # response as a real signup; nothing is created or sent.
        record_audit_event(db, "signup.honeypot_rejected", actor_type=ACTOR_ANONYMOUS)
        db.commit()
        return {"message": _SIGNUP_ACCEPTED}
    email = normalize_email(data.owner_email)
    signup_email_rate_limiter.check(f"signup:{email}", path=request.url.path)
    enforce_global_email_budget(db)
    now = utcnow()

    for _ in range(2):
        existing = _open_unverified_signup(db, email)
        if existing is not None:
            token = _refresh_verification(existing, now)
            row, action = existing, "signup.deduplicated"
            break
        try:
            row, token = _create_pending_signup(db, data, email, now)
            action = "signup.created"
            break
        except IntegrityError:
            # A concurrent request just created the open signup for this
            # email (partial unique index). Roll back ours, dedupe onto theirs.
            db.rollback()
    else:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Please try again.")

    record_audit_event(
        db, action, actor_type=ACTOR_ANONYMOUS, restaurant_id=row.restaurant_id,
        details={"pending_signup_id": row.id},
    )
    db.commit()
    background_tasks.add_task(_send_verification_email, email, token, row.id)
    return {"message": _SIGNUP_ACCEPTED}


@router.post(
    "/resend-verification",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=schemas.GenericMessageOut,
    dependencies=[Depends(signup_ip_rate_limiter), Depends(require_trusted_origin)],
)
def resend_verification(
    data: schemas.EmailOnlyRequest,
    request: Request,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
):
    email = normalize_email(data.email)
    signup_email_rate_limiter.check(f"signup:{email}", path=request.url.path)
    enforce_global_email_budget(db)  # before any lookup: reveals nothing
    row = _open_unverified_signup(db, email)
    if row is not None:
        token = _refresh_verification(row, utcnow())
        record_audit_event(
            db, "signup.verification_resent", actor_type=ACTOR_ANONYMOUS, restaurant_id=row.restaurant_id,
            details={"pending_signup_id": row.id},
        )
        db.commit()
        background_tasks.add_task(_send_verification_email, email, token, row.id)
    return {"message": _RESEND_ACCEPTED}


def _find_by_verification_token(db: Session, raw_token) -> Optional[models.PendingSignup]:
    token = normalize_presented_token(raw_token)
    if token is None:
        return None
    return (
        db.query(models.PendingSignup)
        .filter(models.PendingSignup.email_verification_token_hash == hash_token(token))
        .first()
    )


@router.get(
    "/verify-email",
    response_model=schemas.TokenValidityOut,
    dependencies=[Depends(token_submit_failures)],
)
def validate_verification_token(request: Request, db: Session = Depends(get_db)):
    """Read-only. Never consumes the token."""
    _reject_query_token(request)
    row = _find_by_verification_token(db, request.headers.get("x-signup-token"))
    valid = bool(row and row.email_verified_at is None and row.email_verification_expires_at > utcnow())
    return {"valid": valid}


def _plan_options() -> list[schemas.PlanOptionOut]:
    return [
        schemas.PlanOptionOut(
            plan_code=code,
            display_name=PLAN_LIMITS[code]["display_name"],
            monthly_price_usd=PLAN_LIMITS[code]["monthly_price_usd"],
        )
        for code in PLAN_CODES
    ]


@router.post(
    "/verify-email/confirm",
    response_model=schemas.VerifyEmailConfirmOut,
    dependencies=[Depends(token_submit_failures), Depends(require_trusted_origin)],
)
def confirm_email(data: schemas.TokenSubmit, db: Session = Depends(get_db)):
    row = _find_by_verification_token(db, data.token)
    if row is None:
        raise _INVALID_LINK
    now = utcnow()
    if not atomic_consume(
        db, models.PendingSignup, row.id, "email_verified_at",
        models.PendingSignup.email_verification_expires_at > now,
    ):
        db.rollback()
        raise _INVALID_LINK

    continuation_token, continuation_hash = generate_token()
    row.checkout_access_token_hash = continuation_hash
    row.checkout_access_expires_at = now + CHECKOUT_ACCESS_TTL
    # Issued once per signup and reused by every checkout attempt, so a
    # payment from any of them associates no matter how late Paddle
    # delivers its webhook (review fix H1). Hash-only storage.
    checkout_reference, checkout_reference_hash = generate_token()
    row.checkout_reference_hash = checkout_reference_hash
    restaurant = db.query(models.Restaurant).filter(models.Restaurant.id == row.restaurant_id).one()
    subscription = db.query(models.Subscription).filter(models.Subscription.restaurant_id == row.restaurant_id).one()
    record_audit_event(
        db, "signup.email_verified", actor_type=ACTOR_ANONYMOUS, restaurant_id=row.restaurant_id,
        details={"pending_signup_id": row.id},
    )
    db.commit()
    return schemas.VerifyEmailConfirmOut(
        restaurant_id=restaurant.id,
        restaurant_name=restaurant.name,
        selected_plan_code=subscription.plan_code,
        plans=_plan_options(),
        continuation_token=continuation_token,
        checkout_reference=checkout_reference,
    )


@router.post(
    "/{restaurant_id}/start-checkout",
    response_model=schemas.StartCheckoutOut,
    dependencies=[Depends(token_submit_failures), Depends(require_trusted_origin)],
)
def start_checkout(restaurant_id: int, data: schemas.StartCheckoutRequest, db: Session = Depends(get_db)):
    """Authorized by the continuation token, which is bound to exactly one
    pending restaurant — the path restaurant_id is only cross-checked
    against it, never trusted on its own. The returned checkout_token is
    the same signed, 15-minute token the authenticated dashboard issues;
    the plan actually granted is decided later from the price id Paddle
    reports in its verified webhook, never from anything sent here."""
    if not config.PADDLE_CHECKOUT_TOKEN_SECRET:
        raise HTTPException(status_code=503, detail="Checkout is not available right now.")
    token = normalize_presented_token(data.continuation_token)
    if token is None:
        raise _INVALID_SIGNUP_SESSION
    row = (
        db.query(models.PendingSignup)
        .filter(
            models.PendingSignup.checkout_access_token_hash == hash_token(token),
            models.PendingSignup.restaurant_id == restaurant_id,
        )
        .first()
    )
    now = utcnow()
    if (
        row is None
        or row.email_verified_at is None
        or row.activated_at is not None
        or row.checkout_access_expires_at is None
        or row.checkout_access_expires_at <= now
    ):
        raise _INVALID_SIGNUP_SESSION
    subscription = db.query(models.Subscription).filter(models.Subscription.restaurant_id == restaurant_id).one()
    if subscription.status != PENDING_STATUS:
        raise HTTPException(status_code=409, detail="This restaurant's subscription is already set up.")
    if data.paddle_environment is not None and data.paddle_environment != config.PADDLE_ENVIRONMENT:
        # Batch 1, S1: a page in the other Paddle environment (e.g. a
        # sandbox page in front of a production backend) can never open
        # this checkout, so refuse before changing the plan, marking the
        # signup as "entered checkout" (which would exempt it from the
        # abandoned-signup cleanup) or issuing a checkout token.
        logger.warning(
            "Signup checkout refused: page Paddle environment %s != backend %s (restaurant_id=%s)",
            data.paddle_environment, config.PADDLE_ENVIRONMENT, restaurant_id,
        )
        raise HTTPException(status_code=409, detail=CHECKOUT_ENVIRONMENT_MISMATCH)

    subscription.plan_code = data.plan_code
    if row.checkout_started_at is None:
        row.checkout_started_at = utcnow()
    record_audit_event(
        db, "signup.checkout_started", actor_type=ACTOR_ANONYMOUS, restaurant_id=restaurant_id,
        details={"pending_signup_id": row.id, "plan_code": data.plan_code},
    )
    db.commit()
    return schemas.StartCheckoutOut(
        checkout_token=issue_checkout_token(restaurant_id),
        price_id=PLAN_CODE_TO_PADDLE_PRICE_ID[data.plan_code],
        plan_code=data.plan_code,
        customer_email=row.owner_email,
        paddle_environment=config.PADDLE_ENVIRONMENT,
    )


def _find_activatable(db: Session, raw_token) -> Optional[tuple]:
    token = normalize_presented_token(raw_token)
    if token is None:
        return None
    row = (
        db.query(models.PendingSignup)
        .filter(models.PendingSignup.activation_token_hash == hash_token(token))
        .first()
    )
    if row is None or row.activated_at is not None or row.activation_expires_at is None:
        return None
    if row.activation_expires_at <= utcnow():
        return None
    subscription = db.query(models.Subscription).filter(models.Subscription.restaurant_id == row.restaurant_id).first()
    if subscription is None or subscription.status not in _ACTIVE_STATUSES:
        return None
    restaurant = db.query(models.Restaurant).filter(models.Restaurant.id == row.restaurant_id).one()
    existing = db.query(models.AdminUser).filter(models.AdminUser.email == row.owner_email).first()
    return row, restaurant, existing


def _preview(found) -> schemas.ActivationPreviewOut:
    row, restaurant, existing = found
    return schemas.ActivationPreviewOut(
        restaurant_name=restaurant.name,
        email=row.owner_email,
        existing_account=existing is not None,
    )


@router.get(
    "/activate",
    response_model=schemas.ActivationPreviewOut,
    dependencies=[Depends(token_submit_failures)],
)
def validate_activation_token(request: Request, db: Session = Depends(get_db)):
    """Read-only. Never consumes the token."""
    _reject_query_token(request)
    found = _find_activatable(db, request.headers.get("x-signup-token"))
    if found is None:
        raise _INVALID_LINK
    return _preview(found)


@router.post(
    "/activate/preview",
    response_model=schemas.ActivationPreviewOut,
    dependencies=[Depends(token_submit_failures), Depends(require_trusted_origin)],
)
def preview_activation(data: schemas.TokenSubmit, db: Session = Depends(get_db)):
    """Read-only, like GET /signup/activate, but with the token in a POST
    body — what the shipped frontend uses after the owner clicks
    "Continue", so a token is never sent in any GET request."""
    found = _find_activatable(db, data.token)
    if found is None:
        raise _INVALID_LINK
    return _preview(found)


@router.post(
    "/activate",
    response_model=schemas.ActivateOut,
    dependencies=[Depends(token_submit_failures), Depends(require_trusted_origin)],
)
def activate(data: schemas.ActivateRequest, request: Request, response: Response, db: Session = Depends(get_db)):
    found = _find_activatable(db, data.token)
    if found is None:
        raise _INVALID_LINK
    row, restaurant, existing = found

    if existing is not None:
        # An existing Jantar AI login: link the new restaurant to it only
        # after re-authenticating with that account's existing password.
        # Never creates a duplicate AdminUser; never links silently.
        # Same lockout-safe failure accounting as /auth/login (review fix M1).
        device = ensure_sign_in_allowed(db, request, row.owner_email, existing)
        if existing.platform_role is not None:
            raise HTTPException(
                status_code=409,
                detail="This email belongs to a platform administrator account and cannot own a restaurant. "
                       "Please contact support.",
            )
        if not existing.is_active or not existing.password_hash:
            raise HTTPException(status_code=409, detail="This account cannot be linked. Please contact support.")
        if not verify_password(data.password, existing.password_hash):
            record_sign_in_failure(request, row.owner_email, device)
            record_audit_event(
                db, "signup.link_reauthentication_failed", actor_type=ACTOR_ANONYMOUS,
                actor_admin_user_id=existing.id, restaurant_id=restaurant.id,
            )
            db.commit()
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Incorrect password for your existing Jantar AI account.",
            )
    else:
        device = None
        policy_error = password_policy_error(data.password)
        if policy_error:
            raise HTTPException(status_code=422, detail=policy_error)
        if data.password_confirm != data.password:
            raise HTTPException(status_code=422, detail="The two passwords do not match.")

    now = utcnow()
    if not atomic_consume(
        db, models.PendingSignup, row.id, "activated_at", models.PendingSignup.activation_expires_at > now
    ):
        db.rollback()
        raise _INVALID_LINK

    if existing is not None:
        user = existing
    else:
        # The schema requires an API key identity on every AdminUser; one
        # is generated and its plaintext DISCARDED on the spot. The owner
        # never receives a permanent API key — by email or otherwise —
        # and this unrecoverable key cannot be used by anyone.
        _discarded_plaintext, key_id, key_hash = generate_key()
        user = models.AdminUser(
            key_id=key_id,
            key_hash=key_hash,
            label=row.owner_email,
            email=row.owner_email,
            password_hash=hash_password(data.password),
            password_updated_at=now,
            is_active=True,
        )
        db.add(user)
        db.flush()

    db.add(models.AdminRestaurantAccess(admin_user_id=user.id, restaurant_id=restaurant.id, role=OWNER))
    db.flush()
    db.refresh(user)
    body = start_authenticated_session(db, user, request, response)
    remember_device(db, response, user, device)
    record_audit_event(
        db, "signup.activated", actor_type=AUTH_SESSION, actor_admin_user_id=user.id,
        restaurant_id=restaurant.id,
        details={"pending_signup_id": row.id, "linked_existing_account": existing is not None},
    )
    try:
        db.commit()
    except IntegrityError:
        # e.g. two different signups for the same brand-new email activated
        # at the same instant: the unique email lets only one account be
        # created. Everything (including token consumption) rolls back.
        db.rollback()
        raise HTTPException(status_code=409, detail="Please try again.")

    logger.info("Signup activated (restaurant_id=%s admin_user_id=%s)", restaurant.id, user.id)
    return schemas.ActivateOut(
        **body.model_dump(),
        restaurant_id=restaurant.id,
        linked_existing_account=existing is not None,
    )


@router.post(
    "/resend-activation",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=schemas.GenericMessageOut,
    dependencies=[Depends(signup_ip_rate_limiter), Depends(require_trusted_origin)],
)
def resend_activation(
    data: schemas.EmailOnlyRequest,
    request: Request,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
):
    """Customer-initiated recovery for a paid signup whose activation email
    never arrived. Applies app/account_provisioning.py's policy: the same
    logical event (same Resend idempotency key) when nothing was ever
    accepted by the provider, otherwise an explicit new activation event
    whose new link invalidates the old one. Uniform response either way."""
    email = normalize_email(data.email)
    signup_email_rate_limiter.check(f"activation:{email}", path=request.url.path)
    enforce_global_email_budget(db)  # before any lookup: reveals nothing
    rows = (
        db.query(models.PendingSignup)
        .filter(models.PendingSignup.owner_email == email, models.PendingSignup.activated_at.is_(None))
        .all()
    )
    to_attempt = []
    for row in rows:
        outcome = request_activation_resend(db, row)
        if outcome in ("requeued_same_event", "redelivered_same_link", "reissued_new_event"):
            record_audit_event(
                db, "signup.activation_resend_requested", actor_type=ACTOR_ANONYMOUS,
                restaurant_id=row.restaurant_id, details={"pending_signup_id": row.id, "outcome": outcome},
            )
            to_attempt.append(row.id)
    db.commit()
    for row_id in to_attempt:
        background_tasks.add_task(attempt_activation_send_in_new_session, row_id)
    return {"message": _RESEND_ACCEPTED}


@router.get("/config", response_model=schemas.SignupConfigOut)
def signup_config():
    """Public, non-secret settings the signup page needs (the Turnstile
    SITE key, which is designed to be public; never the secret key)."""
    return {"turnstile_site_key": config.TURNSTILE_SITE_KEY if captcha_enabled() else None}
