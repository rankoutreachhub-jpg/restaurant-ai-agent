"""
Credentialed CORS for the admin/authentication surface (Phase 1):
/admin/*, /auth/*, /signup/*.

The dashboard and auth pages on the frontend origin call the API with
`credentials: "include"` so the session cookie travels. A browser only
lets that page read the response if it carries
`Access-Control-Allow-Credentials: true` AND an exact, echoed
`Access-Control-Allow-Origin` (never "*"). This layer adds exactly that —
and only for config.CREDENTIALED_ORIGINS (an explicit allowlist derived
from ALLOWED_ORIGINS that excludes "null", "*" and plain-http remote
origins; see app/config.py).

Scope is deliberate, mirroring app/widget_cors.py's own path-scoped
pattern: every OTHER path (/chat, /bookings' public parts, /health,
/webhooks/*) keeps reaching the unchanged global CORSMiddleware with
allow_credentials=False, and /widget/* stays fully owned by
widget_cors_middleware, whose "never send Allow-Credentials" invariant is
untouched.

Behaviour on the owned paths:
  - no Origin header              → untouched (not a CORS request).
  - preflight, credentialed origin→ answered here: 200 with the echoed
                                    origin, Allow-Credentials, methods,
                                    and the requested headers.
  - preflight, any other origin   → passed to the global CORSMiddleware,
                                    which keeps its previous, credential-
                                    free decision (so e.g. a local
                                    file:// page still gets its old
                                    non-credentialed answer).
  - actual request                → handled normally; credentialed origins
                                    additionally get the two headers above.

CORS is a browser read-permission mechanism, not authentication: every
request on these paths is still authenticated and authorized server-side
(app/auth.py, app/authz.py), and cookie-authenticated writes still need a
valid CSRF token (app/csrf.py).
"""

import re

from starlette.requests import Request
from starlette.responses import Response

from . import config

_OWNED_PREFIXES = ("/admin", "/auth", "/signup")
_ALLOWED_METHODS = "GET, POST, PUT, PATCH, DELETE, OPTIONS"
_HEADER_LIST_RE = re.compile(r"^[A-Za-z0-9\-, ]*$")


def _owns(path: str) -> bool:
    return any(path == prefix or path.startswith(prefix + "/") for prefix in _OWNED_PREFIXES)


def _add_vary_origin(response: Response) -> None:
    existing = response.headers.get("vary")
    if not existing:
        response.headers["Vary"] = "Origin"
    elif "origin" not in [v.strip().lower() for v in existing.split(",")]:
        response.headers["Vary"] = f"{existing}, Origin"


async def auth_cors_middleware(request: Request, call_next) -> Response:
    if not _owns(request.url.path):
        return await call_next(request)
    origin = request.headers.get("origin")
    if origin is None:
        return await call_next(request)

    credentialed = origin in config.CREDENTIALED_ORIGINS
    is_preflight = request.method == "OPTIONS" and "access-control-request-method" in request.headers

    if is_preflight:
        if not credentialed:
            return await call_next(request)
        requested = request.headers.get("access-control-request-headers", "")
        headers = {
            "Access-Control-Allow-Origin": origin,
            "Access-Control-Allow-Credentials": "true",
            "Access-Control-Allow-Methods": _ALLOWED_METHODS,
            "Access-Control-Max-Age": "600",
            "Vary": "Origin",
        }
        if requested and _HEADER_LIST_RE.match(requested):
            headers["Access-Control-Allow-Headers"] = requested
        return Response(status_code=200, headers=headers)

    response = await call_next(request)
    if credentialed:
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Access-Control-Allow-Credentials"] = "true"
        _add_vary_origin(response)
    return response
