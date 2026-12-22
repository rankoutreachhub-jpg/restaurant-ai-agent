"""
Resend integration: the only place that talks to Resend's API.

It never decides WHETHER to send or to WHOM — callers own that
(app/booking_notifications.py for booking confirmations,
app/routers/signup.py / app/routers/auth_login.py for verification and
password-reset emails, app/account_provisioning.py's outbox for
activation emails). Mirrors app/whatsapp_client.py's shape: typed
exceptions carrying no message content or credentials, and logging
limited to the operational fact of success/failure — never a recipient
address, subject, body, link, or token.

Uses httpx (already a dependency) to POST directly to Resend's REST API
rather than adding the `resend` SDK.

IDEMPOTENCY (activation emails): Resend's documented API accepts an
`Idempotency-Key` header on POST /emails (max 256 chars, honoured for 24
hours; a repeated key with an identical payload returns the original
result instead of sending again; a repeated key with a DIFFERENT payload
is rejected with 409 invalid_idempotent_request; a repeated key while
the original is still in flight is rejected with 409
concurrent_idempotent_requests). send_email passes the header through
when given one; it is the outbox's job to keep the key and payload
stable — see app/account_provisioning.py.

OUTCOME CLASSIFICATION — every failure raises a subclass of
EmailSendError that says what we actually know:
  - EmailNotConfiguredError: nothing was attempted.
  - EmailTransientError: the request provably never reached Resend
    (connection could not be established) or Resend explicitly refused
    it without processing (429). Safe to retry.
  - EmailUncertainError: the request may have been accepted (timeout or
    connection loss after sending, a 5xx, or a concurrent request with
    the same idempotency key still in flight). Only safe to retry with
    the same idempotency key and identical payload, inside the window.
  - EmailPermanentError: Resend rejected the request (4xx validation /
    auth, or an idempotency payload mismatch). Retrying the identical
    request cannot succeed.
A successful return means Resend ACCEPTED the email. It does not mean
the email reached an inbox — bounces, spam filtering and downstream mail
servers are outside this system's control and are not reported here.

TIMEOUTS: an explicit httpx.Timeout bounds each phase (connect 5s;
read/write/pool 10s each), so one call is bounded at roughly 35s worst
case — safely under the outbox's 60s lease (asserted in
app/account_provisioning.py).
"""

import logging
from typing import Optional

import httpx

from . import config

logger = logging.getLogger(__name__)

SEND_TIMEOUT_SECONDS = 10.0
CONNECT_TIMEOUT_SECONDS = 5.0
SEND_TIMEOUT = httpx.Timeout(SEND_TIMEOUT_SECONDS, connect=CONNECT_TIMEOUT_SECONDS)
# Worst case: pool + connect + write + read phases each at their limit.
MAX_REQUEST_SECONDS = CONNECT_TIMEOUT_SECONDS + 3 * SEND_TIMEOUT_SECONDS

RESEND_API_URL = "https://api.resend.com/emails"
IDEMPOTENCY_KEY_MAX_LENGTH = 256


class EmailSendError(Exception):
    """Base class for every email send failure. Carries only a short
    operational `code` — no recipient address, content, or credentials."""

    def __init__(self, message: str, code: str = "error"):
        super().__init__(message)
        self.code = code


class EmailNotConfiguredError(EmailSendError):
    pass


class EmailTransientError(EmailSendError):
    pass


class EmailUncertainError(EmailSendError):
    pass


class EmailPermanentError(EmailSendError):
    pass


def is_email_configured() -> bool:
    """True once both RESEND_API_KEY and EMAIL_FROM are set — the
    minimum needed to attempt a send. Checked before ever constructing a
    request, so an unconfigured deployment never calls out to Resend."""
    return bool(config.RESEND_API_KEY and config.EMAIL_FROM)


def _error_name(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return ""
    return str(body.get("name", "")) if isinstance(body, dict) else ""


def _classify_http_failure(response: httpx.Response) -> EmailSendError:
    status = response.status_code
    name = _error_name(response)
    if status == 409 and name == "concurrent_idempotent_requests":
        return EmailUncertainError("Concurrent request with the same idempotency key", "concurrent_idempotent_request")
    if status == 409:
        return EmailPermanentError("Idempotency key reused with a different payload", "idempotency_payload_mismatch")
    if status == 429:
        return EmailTransientError("Rate limited by provider", "rate_limited")
    if status >= 500:
        return EmailUncertainError("Provider server error", f"http_{status}")
    return EmailPermanentError("Provider rejected the request", f"http_{status}")


def send_email(
    *,
    to_email: str,
    subject: str,
    text: str,
    log_label: str,
    idempotency_key: Optional[str] = None,
) -> Optional[str]:
    """Sends one plain-text email. Returns Resend's message id when it
    reports one. Raises an EmailSendError subclass (see module
    docstring) on any failure. `log_label` is a non-sensitive identifier
    for log lines only (e.g. "booking_id=12")."""
    if not is_email_configured():
        raise EmailNotConfiguredError("Email sending is not configured", "not_configured")
    if idempotency_key is not None and not (0 < len(idempotency_key) <= IDEMPOTENCY_KEY_MAX_LENGTH):
        raise EmailPermanentError("Invalid idempotency key length", "invalid_idempotency_key")

    headers = {"Authorization": f"Bearer {config.RESEND_API_KEY}"}
    if idempotency_key is not None:
        headers["Idempotency-Key"] = idempotency_key
    payload = {"from": config.EMAIL_FROM, "to": [to_email], "subject": subject, "text": text}

    try:
        response = httpx.post(RESEND_API_URL, headers=headers, json=payload, timeout=SEND_TIMEOUT)
    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
        logger.warning("Email send failed before reaching provider (%s)", log_label)
        raise EmailTransientError("Could not connect to provider", "connect_failed") from None
    except httpx.TimeoutException:
        logger.warning("Email send outcome uncertain: timed out after sending (%s)", log_label)
        raise EmailUncertainError("Timed out after sending", "timeout_after_send") from None
    except httpx.HTTPError:
        logger.warning("Email send outcome uncertain: connection lost (%s)", log_label)
        raise EmailUncertainError("Connection lost during request", "connection_lost") from None

    if response.is_success:
        message_id = None
        try:
            body = response.json()
            if isinstance(body, dict) and isinstance(body.get("id"), str):
                message_id = body["id"]
        except ValueError:
            pass
        logger.info("Email accepted by provider (%s)", log_label)
        return message_id

    error = _classify_http_failure(response)
    logger.warning("Email send failed (%s code=%s)", log_label, error.code)
    raise error


def send_booking_confirmation_email(
    *,
    to_email: str,
    restaurant_name: str,
    booking_date: str,
    booking_time: str,
    party_size: int,
    booking_id: int,
    customer_name: Optional[str] = None,
    idempotency_key: Optional[str] = None,
) -> None:
    """
    Sends a plain-text booking confirmation email. Raises EmailSendError
    (or a subclass) on any failure, including "not configured" — callers
    must treat failure as a hard stop for this attempt
    (app/booking_notifications.py logs and moves on; it never lets this
    affect the booking itself).
    """
    subject = f"Booking confirmed at {restaurant_name}"
    # Name in the body only (never the subject/headers), single line: it is
    # customer-supplied text, sent back to that same customer.
    greeting_name = " ".join((customer_name or "").split())
    text = (
        f"Hi{' ' + greeting_name if greeting_name else ''},\n\n"
        f"Your table booking at {restaurant_name} is confirmed:\n\n"
        f"  Date: {booking_date}\n"
        f"  Time: {booking_time}\n"
        f"  Party size: {party_size}\n\n"
        f"Booking reference: #{booking_id}\n\n"
        f"If anything about this booking needs to change, please contact "
        f"the restaurant directly.\n\n"
        f"See you soon!\n"
    )
    send_email(
        to_email=to_email, subject=subject, text=text, log_label=f"booking_id={booking_id}",
        idempotency_key=idempotency_key,
    )


def send_signup_verification_email(*, to_email: str, verify_url: str, pending_signup_id: int) -> None:
    text = (
        "Hi,\n\n"
        "Thanks for signing up for Jantar AI. Please confirm your email "
        "address to continue setting up your restaurant:\n\n"
        f"{verify_url}\n\n"
        "This link expires in 24 hours and can be used once. If you didn't "
        "sign up for Jantar AI, you can safely ignore this email.\n\n"
        "— The Jantar AI team\n"
    )
    send_email(
        to_email=to_email,
        subject="Confirm your email for Jantar AI",
        text=text,
        log_label=f"verification pending_signup_id={pending_signup_id}",
    )


def render_account_activation_email(*, activation_url: str) -> tuple[str, str]:
    """(subject, text) for an activation email. Depends ONLY on the
    activation URL, which is itself derived deterministically from the
    activation event — so every retry renders a byte-identical payload,
    as Resend's idempotency check requires. No mutable data (e.g. a
    restaurant name that could be edited between retries) is included."""
    subject = "Activate your Jantar AI account"
    text = (
        "Hi,\n\n"
        "Your Jantar AI subscription is active. Set your password to access "
        "your restaurant dashboard:\n\n"
        f"{activation_url}\n\n"
        "This link expires in 72 hours and can be used once. If you already "
        "have a Jantar AI account with this email, you will be asked for "
        "your existing password instead.\n\n"
        "If you didn't sign up for Jantar AI, please contact support.\n\n"
        "— The Jantar AI team\n"
    )
    return subject, text


def send_account_activation_email(
    *, to_email: str, activation_url: str, idempotency_key: str, pending_signup_id: int
) -> Optional[str]:
    subject, text = render_account_activation_email(activation_url=activation_url)
    return send_email(
        to_email=to_email,
        subject=subject,
        text=text,
        idempotency_key=idempotency_key,
        log_label=f"activation pending_signup_id={pending_signup_id}",
    )


def send_password_reset_email(*, to_email: str, reset_url: str, admin_user_id: int) -> None:
    text = (
        "Hi,\n\n"
        "We received a request to reset your Jantar AI password. Use this "
        "link to choose a new one:\n\n"
        f"{reset_url}\n\n"
        "This link expires in 30 minutes and can be used once. Resetting "
        "your password signs you out of every device.\n\n"
        "If you didn't request this, you can ignore this email — your "
        "password will not change.\n\n"
        "— The Jantar AI team\n"
    )
    send_email(
        to_email=to_email,
        subject="Reset your Jantar AI password",
        text=text,
        log_label=f"password_reset admin_user_id={admin_user_id}",
    )
