"""
Manager overview API (Receptionist Task 15; figures from app/operations.py).

Read-only. operations.view is held by owners and managers (platform
support read-only); every other role gets 403 and keeps using its own
tabs. Restaurant-scoped like every admin resource (another restaurant is a
404). The assistant endpoint is a POST (it carries a question) and so needs
the session's CSRF token, but it never changes any restaurant data; its
use is audit-logged without the question text.
"""

import logging
from datetime import date
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from .. import manager_assistant, operations
from ..audit import record_audit_event
from ..auth import AdminIdentity, get_current_admin
from ..authz import require_restaurant_access
from ..database import get_db
from ..rate_limit import admin_rate_limiter
from ..roles import OPERATIONS_VIEW

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin", tags=["Admin - Operations"], dependencies=[Depends(admin_rate_limiter)])


class ManagerQuestion(BaseModel):
    question: str = Field(min_length=1, max_length=1000)


@router.get("/restaurant/{restaurant_id}/operations/overview")
def overview(restaurant_id: int, day: Optional[date] = Query(default=None, alias="date"),
             db: Session = Depends(get_db), current_admin: AdminIdentity = Depends(get_current_admin)):
    restaurant = require_restaurant_access(restaurant_id, db, current_admin, permission=OPERATIONS_VIEW)
    try:
        day = operations.check_day(day)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error))
    return operations.overview(db, restaurant, day)


@router.post("/restaurant/{restaurant_id}/operations/assistant")
def assistant(restaurant_id: int, body: ManagerQuestion, db: Session = Depends(get_db),
              current_admin: AdminIdentity = Depends(get_current_admin)):
    restaurant = require_restaurant_access(restaurant_id, db, current_admin, permission=OPERATIONS_VIEW)
    try:
        result = manager_assistant.ask(db, restaurant, body.question)
    except Exception:
        logger.exception("Manager assistant failed (restaurant_id=%s)", restaurant_id)
        raise HTTPException(status_code=502, detail="The manager assistant is unavailable right now. "
                                                    "Nothing was changed.")
    db.rollback()          # read-only: nothing the tools touched is ever saved
    record_audit_event(db, "operations.assistant_used", actor=current_admin, restaurant_id=restaurant_id,
                       details={"tools": result["sources"]})
    db.commit()
    return result
