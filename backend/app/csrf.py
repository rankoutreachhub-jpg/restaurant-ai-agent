"""
CSRF protection for cookie-authenticated requests (Phase 1).

Double-submit pattern, adapted for a frontend and API on DIFFERENT hosts
(https://jantarai.com -> https://api.jantarai.com):

  - At login/activation the API sets a random `__Host-csrf_token` cookie.
    `__Host-` forces it to be host-only to the API host, so NO page on the
    frontend host can read it through document.cookie (and the frontend
    never tries). The browser still sends it automatically on the
    frontend's credentialed requests to the API (same site, SameSite=Lax).
  - The same value is returned in the login/activation JSON body (and by
    GET /auth/csrf). The frontend keeps it in page memory and sends it in
    the X-CSRF-Token header on every state-changing request.
  - verify_csrf compares header and cookie with secrets.compare_digest.

Why an attacker cannot forge it: the value is only ever disclosed in
response bodies that credentialed CORS (app/auth_cors.py) lets ONLY the
allowlisted frontend origin read, and a third-party page cannot read the
API host's cookies either. It also cannot add a custom header to a
cross-origin request without a preflight that the origin allowlist
rejects.

Applies only to requests authenticated by the session cookie. Requests
authenticated by an X-Admin-API-Key header are inherently CSRF-immune
(a browser never attaches that header automatically), so the existing
API-key clients are unaffected.

SameSite=Lax on both cookies is an independent second layer: browsers do
not send them on cross-site subresource/POST requests at all.
"""

import secrets

from fastapi import HTTPException, Request, status

from . import config
from .sessions import CSRF_COOKIE_NAME, CSRF_HEADER_NAME

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def csrf_failure() -> HTTPException:
    return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="CSRF validation failed.")


def verify_csrf(request: Request) -> None:
    """Raises 403 unless the CSRF cookie and header are both present and
    equal (constant-time comparison). Safe methods are exempt."""
    if request.method in SAFE_METHODS:
        return
    cookie_value = request.cookies.get(CSRF_COOKIE_NAME)
    header_value = request.headers.get(CSRF_HEADER_NAME)
    if not cookie_value or not header_value:
        raise csrf_failure()
    if not secrets.compare_digest(cookie_value.encode("utf-8"), header_value.encode("utf-8")):
        raise csrf_failure()


def require_trusted_origin(request: Request) -> None:
    """For the unauthenticated state-changing auth/signup endpoints
    (login, signup, activation, password reset), which have no session
    yet and so no CSRF token: if a browser sent an Origin header, it must
    be one of config.CREDENTIALED_ORIGINS. This blocks login CSRF (a
    third-party page silently signing a victim into an attacker's account)
    and cross-site abuse of the signup endpoints. Requests with no Origin
    header (non-browser clients) are unaffected — they cannot carry a
    victim's cookies anyway. These endpoints also only accept JSON
    bodies, which a cross-site HTML form cannot send."""
    origin = request.headers.get("origin")
    if origin is not None and origin not in config.CREDENTIALED_ORIGINS:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Origin not allowed.")
