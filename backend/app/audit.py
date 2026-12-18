"""
Append-only audit trail writer (Phase 1 — see app/models.py:AuditEvent).

The only function that writes AuditEvent rows. It adds the row to the
caller's session without committing, so an audit record is committed
atomically with the action it describes (and rolled back with it).

`details` must never carry secrets or credentials. As defence in depth,
any key whose name suggests sensitive content is dropped before the row
is written — callers should never pass one in the first place.
"""

import json
import logging
from typing import Optional

from sqlalchemy.orm import Session

from . import models

logger = logging.getLogger(__name__)

_FORBIDDEN_KEY_FRAGMENTS = ("password", "token", "secret", "api_key", "cookie", "session_id", "hash")

ACTOR_ANONYMOUS = "anonymous"
ACTOR_SYSTEM = "system"


def _safe_details(details: Optional[dict]) -> Optional[str]:
    if not details:
        return None
    safe = {}
    for key, value in details.items():
        if any(fragment in key.lower() for fragment in _FORBIDDEN_KEY_FRAGMENTS):
            logger.warning("Audit detail key dropped as potentially sensitive (key=%s)", key)
            continue
        safe[key] = value
    return json.dumps(safe, default=str, sort_keys=True) if safe else None


def record_audit_event(
    db: Session,
    action: str,
    *,
    actor=None,
    actor_type: Optional[str] = None,
    actor_admin_user_id: Optional[int] = None,
    restaurant_id: Optional[int] = None,
    details: Optional[dict] = None,
) -> None:
    """
    `actor` may be an app.auth.AdminIdentity; its auth method and admin
    user id are recorded. Otherwise pass actor_type ("anonymous" for an
    unauthenticated request, "system" for background work) and,
    optionally, actor_admin_user_id.
    """
    if actor is not None:
        actor_type = actor.auth_method
        actor_admin_user_id = actor.admin_user_id
    db.add(models.AuditEvent(
        action=action,
        actor_type=actor_type or ACTOR_ANONYMOUS,
        actor_admin_user_id=actor_admin_user_id,
        restaurant_id=restaurant_id,
        details=_safe_details(details),
    ))
