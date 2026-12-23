"""
Admin access to persisted conversations (Stage 3 Step 5).

Receptionist Task 4 adds the one write: POST .../resolve-handoff, which
only clears the AI staff-handoff flag (conversations.manage). Messages
themselves stay read-only.

Protected identically to every other restaurant-scoped admin resource:
get_current_admin + require_restaurant_access, reused verbatim — no new
authentication or authorization mechanism. The public_token is never
exposed here; admins address a conversation by its plain integer id,
exactly like every other admin resource's URL convention. There is no
endpoint to edit or delete messages — there is no legitimate reason for
an admin to edit or delete a customer's message, and retention/deletion is a deliberately
separate, future concern (see README, "Conversation persistence").
"""

from datetime import datetime, timezone
from typing import List, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from .. import models, schemas, support
from ..audit import record_audit_event
from ..auth import AdminIdentity, get_current_admin
from ..authz import require_restaurant_access
from ..roles import CONVERSATIONS_MANAGE, CONVERSATIONS_VIEW
from ..database import get_db
from ..rate_limit import admin_rate_limiter

router = APIRouter(
    prefix="/admin",
    tags=["Admin - Conversations"],
    dependencies=[Depends(admin_rate_limiter)],
)

DEFAULT_PAGE_LIMIT = 50
MAX_PAGE_LIMIT = 200


def _get_conversation_or_404(db: Session, restaurant_id: int, conversation_id: int) -> models.Conversation:
    conversation = (
        db.query(models.Conversation)
        .filter(
            models.Conversation.id == conversation_id,
            models.Conversation.restaurant_id == restaurant_id,
        )
        .first()
    )
    if not conversation:
        raise HTTPException(status_code=404, detail="Conversation not found")
    return conversation


@router.get("/restaurant/{restaurant_id}/conversations", response_model=List[schemas.ConversationOut])
def list_conversations(
    restaurant_id: int,
    limit: int = Query(default=DEFAULT_PAGE_LIMIT, ge=1, le=MAX_PAGE_LIMIT),
    offset: int = Query(default=0, ge=0),
    needs_attention: Optional[bool] = Query(
        default=None,
        description="true: only conversations the AI handed to staff and not yet resolved "
                    "(oldest request first); false: only those without an open handoff.",
    ),
    db: Session = Depends(get_db),
    current_admin: AdminIdentity = Depends(get_current_admin),
):
    require_restaurant_access(restaurant_id, db, current_admin, permission=CONVERSATIONS_VIEW)

    query = db.query(models.Conversation).filter(models.Conversation.restaurant_id == restaurant_id)
    if needs_attention is not None:
        query = query.filter(models.Conversation.needs_attention.is_(needs_attention))
    if needs_attention:
        order = (models.Conversation.handoff_requested_at.asc(), models.Conversation.id.asc())
    else:
        order = (models.Conversation.updated_at.desc(),)
    return (
        query
        .order_by(*order)
        .offset(offset)
        .limit(limit)
        .all()
    )


@router.get(
    "/restaurant/{restaurant_id}/conversations/{conversation_id}/messages",
    response_model=List[schemas.MessageOut],
)
def list_conversation_messages(
    restaurant_id: int,
    conversation_id: int,
    limit: int = Query(default=DEFAULT_PAGE_LIMIT, ge=1, le=MAX_PAGE_LIMIT),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
    current_admin: AdminIdentity = Depends(get_current_admin),
):
    require_restaurant_access(restaurant_id, db, current_admin, permission=CONVERSATIONS_VIEW)
    conversation = _get_conversation_or_404(db, restaurant_id, conversation_id)

    return (
        db.query(models.Message)
        .filter(models.Message.conversation_id == conversation.id)
        .order_by(models.Message.created_at.asc())
        .offset(offset)
        .limit(limit)
        .all()
    )


@router.post(
    "/restaurant/{restaurant_id}/conversations/{conversation_id}/resolve-handoff",
    response_model=schemas.ConversationOut,
)
def resolve_handoff(
    restaurant_id: int,
    conversation_id: int,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    current_admin: AdminIdentity = Depends(get_current_admin),
):
    """Receptionist Task 4: a member of staff marks an AI handoff as dealt
    with. Requires conversations.manage (owner, manager, front desk) at
    THIS restaurant; another restaurant's conversation is a 404. Idempotent:
    resolving an already-resolved conversation changes nothing. A later
    handoff in the same conversation starts a new one (and may email again)."""
    require_restaurant_access(restaurant_id, db, current_admin, permission=CONVERSATIONS_MANAGE)
    conversation = _get_conversation_or_404(db, restaurant_id, conversation_id)
    if conversation.needs_attention:
        conversation.needs_attention = False
        conversation.handoff_resolved_at = datetime.now(timezone.utc).replace(tzinfo=None)  # naive UTC
        record_audit_event(
            db, "conversation.handoff_resolved", actor=current_admin, restaurant_id=restaurant_id,
            details={"conversation_id": conversation.id},
        )
        db.commit()
        # Receptionist Task 13: the linked support case is resolved the same
        # way as from the Support inbox (history + customer update).
        case = support.open_case_for(db, conversation.id)
        if case is not None and support.RESOLVED in support.TRANSITIONS.get(case.status, ()):
            try:
                for message_id in support.change_status(db, case, support.RESOLVED, case.version, current_admin):
                    background_tasks.add_task(support.deliver_message_task, message_id)
            except support.CaseConflict:
                pass                       # changed meanwhile in the Support inbox; nothing to undo
        db.refresh(conversation)
    return conversation
