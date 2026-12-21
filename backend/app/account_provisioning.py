"""
Activation-email transactional outbox (Jantar AI Phase 1).

WHAT EACH LAYER GUARANTEES — and what nothing here guarantees:

  1. Our database guarantees at most ONE worker is the authoritative
     sender for a given attempt. A worker may call Resend only after a
     single conditional UPDATE (claim_activation) flipped the row to
     "sending" with a fresh lease token and reported row count exactly 1.
     Every later write for that attempt is conditioned on that same lease
     token, so a worker whose lease expired and was reclaimed can never
     overwrite the newer worker's result.

  2. Resend's documented Idempotency-Key guarantees that requests with
     the same key and identical payload, within 24 hours, are processed
     once (a repeat returns the original result). This is the ONLY layer
     that covers the case a database lock cannot: worker A's request is
     still in flight when its lease expires, worker B reclaims and sends
     again, and A's request also completes. Both carry the same key, so
     Resend dispatches one email. This layer is Resend's documented
     contract — we rely on it; we cannot independently prove it.

  3. NOTHING here guarantees exactly-once inbox delivery. "sent" means
     Resend ACCEPTED the email. Bounces, spam filtering and downstream
     mail servers are outside this system's control.

STABLE KEY AND IDENTICAL PAYLOAD. Each logical activation email is one
"activation event", identified by PendingSignup.activation_event_id
(random, generated once when the event is queued). From it:
    idempotency key = "activation-email:{pending_signup_id}:{event_id}"
    token           = HMAC-SHA256(ACTIVATION_TOKEN_SECRET,
                                  "activation:{pending_signup_id}:{event_id}")
The token is derived, never stored (only its sha256 hash is), so any
worker can re-render a byte-identical email on any retry. Retries, lease
reclaims, and a manual resend of the SAME event never change either.

THE 24-HOUR RULE. Resend's idempotency protection lasts 24 hours from
the first request. Automatic sending of an event is only allowed while
now < activation_first_attempted_at + 23h (a 1h safety margin for clock
skew and request latency); the retry schedule below spans ~90 minutes
worst case, far inside that. Once the window closes, automation stops:
the event becomes "failed" if the provider definitely never accepted it,
or "uncertain" if any attempt might have been accepted (timeout after
sending, 5xx, a concurrent same-key request, or a worker lost
mid-send). Neither is ever retried automatically, and no fresh key is
ever minted silently for the same event.

MANUAL RECOVERY (request_activation_resend):
  - queued           → same event, same key, just made due now.
  - failed (provider definitely never accepted, link still valid)
                     → same event, same key, identical payload, requeued.
  - sent / uncertain, link still valid (Hardening Batch 2, B2-4)
                     → the SAME link re-delivered: same event id and token
                       (the link in the inbox keeps working), a new
                       idempotency key "…:resend-{n}" so Resend sends a
                       fresh email instead of returning the cached result.
                       At most MAX_REDELIVERIES_PER_LINK times per link.
  - link expired     → an explicit NEW activation event: new event id,
                       new token (the old link is dead anyway), new
                       idempotency key.

RETRY POLICY: at most 5 attempts per event (a lease reclaim counts as an
attempt). After the n-th failed attempt the next is due after
RETRY_BACKOFF[n-1] (1m, 5m, 15m, 60m; the 4h step would apply only to a
6th attempt). Permanent failures (4xx, idempotency payload mismatch) are
never retried.
"""

import base64
import hashlib
import hmac
import logging
import secrets
from collections import Counter
from datetime import datetime, timedelta
from typing import Callable, Optional

from sqlalchemy import and_, case, func, or_, select, update
from sqlalchemy.orm import Session

from . import config, email_client, models
from .database import SessionLocal
from .signup_tokens import ACTIVATION_TTL, hash_token, utcnow

logger = logging.getLogger(__name__)

STATUS_NOT_NEEDED = "not_needed"
STATUS_QUEUED = "queued"
STATUS_SENDING = "sending"
STATUS_SENT = "sent"
STATUS_FAILED = "failed"
STATUS_UNCERTAIN = "uncertain"

LEASE_DURATION = timedelta(seconds=60)
# Manual re-deliveries of one still-valid activation link (B2-4).
MAX_REDELIVERIES_PER_LINK = 5
MAX_ACTIVATION_ATTEMPTS = 5
RETRY_BACKOFF = (
    timedelta(minutes=1),
    timedelta(minutes=5),
    timedelta(minutes=15),
    timedelta(minutes=60),
    timedelta(hours=4),
)
PROVIDER_IDEMPOTENCY_WINDOW = timedelta(hours=24)
AUTOMATIC_SEND_WINDOW = timedelta(hours=23)
SWEEP_INTERVAL_SECONDS = 30

# A single Resend call must always finish (or time out) well before its
# lease can expire — so no heartbeat/lease renewal is needed.
assert email_client.MAX_REQUEST_SECONDS < LEASE_DURATION.total_seconds()
# The worst-case automatic schedule (every backoff used, every attempt
# taking a full lease plus a sweep interval) fits inside the window.
assert (
    sum(RETRY_BACKOFF[: MAX_ACTIVATION_ATTEMPTS - 1], timedelta())
    + MAX_ACTIVATION_ATTEMPTS * (LEASE_DURATION + timedelta(seconds=SWEEP_INTERVAL_SECONDS))
) < AUTOMATIC_SEND_WINDOW < PROVIDER_IDEMPOTENCY_WINDOW
assert len(RETRY_BACKOFF) >= MAX_ACTIVATION_ATTEMPTS - 1

_P = models.PendingSignup


class ActivationNotConfiguredError(Exception):
    pass


def is_activation_sending_configured() -> bool:
    return bool(
        config.ACTIVATION_TOKEN_SECRET
        and config.FRONTEND_BASE_URL
        and email_client.is_email_configured()
    )


def derive_activation_token(pending_signup_id: int, event_id: str) -> str:
    if not config.ACTIVATION_TOKEN_SECRET:
        raise ActivationNotConfiguredError("ACTIVATION_TOKEN_SECRET is not set")
    digest = hmac.new(
        config.ACTIVATION_TOKEN_SECRET.encode("utf-8"),
        f"activation:{pending_signup_id}:{event_id}".encode("utf-8"),
        hashlib.sha256,
    ).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def activation_idempotency_key(pending_signup_id: int, event_id: str, delivery_seq: int = 0) -> str:
    # delivery_seq 0 keeps the original key exactly (emails already in
    # flight are unaffected); each manual re-delivery of the same link
    # gets its own key so Resend sends it instead of returning the cached
    # result (B2-4).
    base = f"activation-email:{pending_signup_id}:{event_id}"
    return base if not delivery_seq else f"{base}:resend-{delivery_seq}"


def activation_url(token: str) -> str:
    # A URL FRAGMENT, not a query string: browsers never send the part
    # after '#' to any server, so the token never appears in frontend
    # hosting logs, backend logs, or a Referer header.
    return f"{config.FRONTEND_BASE_URL}/activate.html#token={token}"


# ---------------------------------------------------------------------------
# Queueing (runs inside the caller's transaction; never commits)
# ---------------------------------------------------------------------------

def _start_new_event(row: models.PendingSignup, now: datetime) -> None:
    event_id = secrets.token_hex(16)
    row.activation_event_id = event_id
    row.activation_token_hash = (
        hash_token(derive_activation_token(row.id, event_id)) if config.ACTIVATION_TOKEN_SECRET else None
    )
    row.activation_expires_at = now + ACTIVATION_TTL
    row.activation_status = STATUS_QUEUED
    row.activation_attempts = 0
    row.activation_lease_token = None
    row.activation_lease_expires_at = None
    row.next_attempt_at = now
    row.activation_first_attempted_at = None
    row.activation_last_attempted_at = None
    row.activation_outcome_uncertain = False
    row.activation_last_error = None
    row.activation_queued_at = now
    row.activation_delivery_seq = 0


def queue_activation(db: Session, row: models.PendingSignup, now: Optional[datetime] = None) -> bool:
    """Queues the activation email for a signup whose subscription just
    became paid. Idempotent: duplicate or later webhooks for the same
    signup never create a second activation event. Does not commit — the
    caller commits it atomically with the subscription change."""
    if row.activated_at is not None or row.activation_status != STATUS_NOT_NEEDED:
        return False
    _start_new_event(row, now or utcnow())
    return True


def queue_activation_for_restaurant(db: Session, restaurant_id: int) -> Optional[int]:
    """Returns the PendingSignup id if an activation was newly queued."""
    row = db.query(_P).filter(_P.restaurant_id == restaurant_id).first()
    if row is None:
        return None
    return row.id if queue_activation(db, row) else None


# ---------------------------------------------------------------------------
# Claim / finish (each is its own committed statement)
# ---------------------------------------------------------------------------

def _claimable(now: datetime):
    eligible_queued = and_(
        _P.activation_status == STATUS_QUEUED,
        or_(_P.next_attempt_at.is_(None), _P.next_attempt_at <= now),
    )
    expired_lease = and_(
        _P.activation_status == STATUS_SENDING,
        _P.activation_lease_expires_at < now,
    )
    within_window = or_(
        _P.activation_first_attempted_at.is_(None),
        _P.activation_first_attempted_at > now - AUTOMATIC_SEND_WINDOW,
    )
    return and_(
        _P.activated_at.is_(None),
        _P.activation_event_id.isnot(None),
        _P.activation_expires_at > now,
        _P.activation_attempts < MAX_ACTIVATION_ATTEMPTS,
        within_window,
        or_(eligible_queued, expired_lease),
    )


def claim_activation(db: Session, row_id: int, now: datetime) -> Optional[str]:
    """Atomically claims one row for one send attempt. Returns the new
    lease token if (and only if) this call's UPDATE changed exactly one
    row; otherwise None and the caller must not send."""
    lease_token = secrets.token_urlsafe(16)
    reclaiming = _P.activation_status == STATUS_SENDING
    result = db.execute(
        update(_P)
        .where(_P.id == row_id, _claimable(now))
        .values(
            activation_status=STATUS_SENDING,
            activation_lease_token=lease_token,
            activation_lease_expires_at=now + LEASE_DURATION,
            activation_attempts=_P.activation_attempts + 1,
            activation_last_attempted_at=now,
            activation_first_attempted_at=func.coalesce(_P.activation_first_attempted_at, now),
            # Reclaiming an expired lease: the previous worker may well
            # have reached Resend before it died, so this event's outcome
            # is uncertain from here on.
            activation_outcome_uncertain=case((reclaiming, True), else_=_P.activation_outcome_uncertain),
            activation_last_error=case((reclaiming, "lease_expired"), else_=_P.activation_last_error),
        )
        .execution_options(synchronize_session=False)
    )
    db.commit()
    return lease_token if result.rowcount == 1 else None


def _finish(db: Session, row_id: int, lease_token: str, **values) -> bool:
    """Applies an attempt's result ONLY if this worker still holds the
    lease. False means another worker reclaimed it; this result is then
    discarded (Resend's idempotency key covers any duplicate send)."""
    result = db.execute(
        update(_P)
        .where(
            _P.id == row_id,
            _P.activation_status == STATUS_SENDING,
            _P.activation_lease_token == lease_token,
        )
        .values(activation_lease_token=None, activation_lease_expires_at=None, **values)
        .execution_options(synchronize_session=False)
    )
    db.commit()
    return result.rowcount == 1


def _failure_values(row: models.PendingSignup, error: email_client.EmailSendError, now: datetime) -> dict:
    uncertain = bool(row.activation_outcome_uncertain) or isinstance(error, email_client.EmailUncertainError)
    permanent = isinstance(error, email_client.EmailPermanentError)
    if not permanent and row.activation_attempts < MAX_ACTIVATION_ATTEMPTS:
        next_at = now + RETRY_BACKOFF[row.activation_attempts - 1]
        if next_at < row.activation_first_attempted_at + AUTOMATIC_SEND_WINDOW:
            return {
                "activation_status": STATUS_QUEUED,
                "next_attempt_at": next_at,
                "activation_outcome_uncertain": uncertain,
                "activation_last_error": error.code,
            }
    return {
        "activation_status": STATUS_UNCERTAIN if uncertain else STATUS_FAILED,
        "next_attempt_at": None,
        "activation_outcome_uncertain": uncertain,
        "activation_last_error": error.code,
    }


def attempt_activation_send(db: Session, row_id: int, now: Optional[datetime] = None) -> str:
    """One claim-send-finish cycle for one row. Returns a short outcome
    string (for logs/tests): "not_configured", "not_claimed", "sent",
    "retry_scheduled", "failed", "uncertain", or "stale_result_discarded"."""
    now = now or utcnow()
    if not is_activation_sending_configured():
        return "not_configured"

    lease_token = claim_activation(db, row_id, now)
    if lease_token is None:
        return "not_claimed"

    row = db.execute(select(_P).where(_P.id == row_id).execution_options(populate_existing=True)).scalar_one()
    token = derive_activation_token(row.id, row.activation_event_id)
    token_hash = hash_token(token)
    if row.activation_token_hash != token_hash:
        db.execute(
            update(_P)
            .where(_P.id == row_id, _P.activation_lease_token == lease_token)
            .values(activation_token_hash=token_hash)
            .execution_options(synchronize_session=False)
        )
        db.commit()

    try:
        email_client.send_account_activation_email(
            to_email=row.owner_email,
            activation_url=activation_url(token),
            idempotency_key=activation_idempotency_key(row.id, row.activation_event_id, row.activation_delivery_seq or 0),
            pending_signup_id=row.id,
        )
    except email_client.EmailSendError as exc:
        values = _failure_values(row, exc, now)
    except Exception:
        logger.exception("Unexpected error sending activation email (pending_signup_id=%s)", row_id)
        values = _failure_values(row, email_client.EmailUncertainError("unexpected", "unexpected_error"), now)
    else:
        values = {"activation_status": STATUS_SENT, "next_attempt_at": None, "activation_last_error": None}

    if not _finish(db, row_id, lease_token, **values):
        logger.warning("Activation send result discarded: lease no longer held (pending_signup_id=%s)", row_id)
        return "stale_result_discarded"

    outcome = {
        STATUS_SENT: "sent", STATUS_QUEUED: "retry_scheduled",
        STATUS_FAILED: "failed", STATUS_UNCERTAIN: "uncertain",
    }[values["activation_status"]]
    log = logger.info if outcome in ("sent", "retry_scheduled") else logger.warning
    log("Activation email attempt (pending_signup_id=%s outcome=%s)", row_id, outcome)
    return outcome


# ---------------------------------------------------------------------------
# Finalizing rows automation can no longer touch
# ---------------------------------------------------------------------------

def finalize_stuck_activations(db: Session, now: datetime) -> int:
    """Moves rows that can never be claimed again into a terminal state,
    so they are surfaced for manual recovery instead of silently sitting
    in queued/sending forever. Commits. Returns rows changed."""
    window_closed = and_(
        _P.activation_first_attempted_at.isnot(None),
        _P.activation_first_attempted_at <= now - AUTOMATIC_SEND_WINDOW,
    )
    link_expired = _P.activation_expires_at <= now

    dead_sender = db.execute(
        update(_P)
        .where(
            _P.activation_status == STATUS_SENDING,
            _P.activation_lease_expires_at < now,
            or_(_P.activation_attempts >= MAX_ACTIVATION_ATTEMPTS, window_closed, link_expired),
        )
        .values(
            activation_status=STATUS_UNCERTAIN,
            activation_lease_token=None,
            activation_lease_expires_at=None,
            activation_outcome_uncertain=True,
            activation_last_error="lease_expired",
            next_attempt_at=None,
        )
        .execution_options(synchronize_session=False)
    )
    closed_queue = db.execute(
        update(_P)
        .where(_P.activation_status == STATUS_QUEUED, or_(window_closed, link_expired))
        .values(
            activation_status=case(
                (_P.activation_outcome_uncertain.is_(True), STATUS_UNCERTAIN), else_=STATUS_FAILED
            ),
            next_attempt_at=None,
            activation_last_error=case(
                (link_expired, "link_expired"), else_="idempotency_window_closed"
            ),
        )
        .execution_options(synchronize_session=False)
    )
    db.commit()
    return dead_sender.rowcount + closed_queue.rowcount


# ---------------------------------------------------------------------------
# Sweep (periodic, from app/main.py's lifespan) and manual recovery
# ---------------------------------------------------------------------------

def run_activation_outbox_sweep(
    now: Optional[datetime] = None,
    batch_size: int = 25,
    session_factory: Callable[[], Session] = SessionLocal,
) -> dict:
    now = now or utcnow()
    db = session_factory()
    try:
        finalized = finalize_stuck_activations(db, now)
        if not is_activation_sending_configured():
            return {"finalized": finalized, "outcomes": {}, "configured": False}
        row_ids = db.execute(
            select(_P.id).where(_claimable(now)).order_by(_P.next_attempt_at, _P.id).limit(batch_size)
        ).scalars().all()
        outcomes = Counter(attempt_activation_send(db, row_id, now) for row_id in row_ids)
        return {"finalized": finalized, "outcomes": dict(outcomes), "configured": True}
    finally:
        db.close()


def attempt_activation_send_in_new_session(pending_signup_id: int) -> None:
    """BackgroundTasks entry point (the fast path right after a webhook or
    a manual resend). Never raises: the periodic sweep is the safety net."""
    db = SessionLocal()
    try:
        attempt_activation_send(db, pending_signup_id)
    except Exception:
        logger.exception("Activation fast-path attempt failed (pending_signup_id=%s)", pending_signup_id)
    finally:
        db.close()


def request_activation_resend(db: Session, row: models.PendingSignup, now: Optional[datetime] = None) -> str:
    """Manual recovery (customer "resend" link, or a platform admin).
    Does not commit. See the module docstring for the policy."""
    now = now or utcnow()
    if row.activated_at is not None:
        return "already_activated"
    status = row.activation_status
    if status == STATUS_NOT_NEEDED:
        return "not_eligible"
    if status == STATUS_SENDING:
        return "in_progress"
    link_valid = row.activation_expires_at is not None and row.activation_expires_at > now
    if status == STATUS_QUEUED and link_valid:
        if row.next_attempt_at is None or row.next_attempt_at > now:
            row.next_attempt_at = now
        return "requeued_same_event"
    if status == STATUS_FAILED and not row.activation_outcome_uncertain and link_valid:
        row.activation_status = STATUS_QUEUED
        row.activation_attempts = 0
        row.activation_first_attempted_at = None
        row.activation_lease_token = None
        row.activation_lease_expires_at = None
        row.next_attempt_at = now
        row.activation_last_error = None
        return "requeued_same_event"
    if link_valid:
        # Hardening Batch 2 (B2-4): the email was sent (or may have been),
        # and its link still works. Deliver the SAME link again under a new
        # Idempotency-Key instead of minting a new token — an anonymous
        # "resend" request for someone's email must never invalidate the
        # link already sitting in their inbox. Activation stays single-use
        # (activated_at is consumed atomically), and re-deliveries per link
        # are capped so a link can't be used to flood an inbox.
        if (row.activation_delivery_seq or 0) >= MAX_REDELIVERIES_PER_LINK:
            return "redelivery_limit_reached"
        row.activation_delivery_seq = (row.activation_delivery_seq or 0) + 1
        row.activation_status = STATUS_QUEUED
        row.activation_attempts = 0
        row.activation_first_attempted_at = None
        row.activation_last_attempted_at = None
        row.activation_lease_token = None
        row.activation_lease_expires_at = None
        row.activation_outcome_uncertain = False
        row.next_attempt_at = now
        row.activation_last_error = None
        return "redelivered_same_link"
    # The link has expired: only a NEW link can help.
    _start_new_event(row, now)
    return "reissued_new_event"
