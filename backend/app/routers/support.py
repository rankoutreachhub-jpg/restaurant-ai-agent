"""
Support inbox API (Receptionist Task 13; see app/support.py).

Restaurant-scoped like every other admin resource: get_current_admin +
require_restaurant_access, with support.view to read and support.manage
to assign, reply, add internal notes and change status/priority (owner,
manager, front desk; platform support is read-only; kitchen staff,
waiters and accountants have no access). Another restaurant's case is a
404. Every change names the case version the member of staff saw; a stale
change gets 409 with the current case and nothing changes. Staff actions
are audit-logged (ids and values only — never message bodies). Staff
replies and the resolution update are delivered in the background and
report their real delivery status.
"""

from typing import List, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from fastapi.responses import JSONResponse
from sqlalchemy import or_
from sqlalchemy.orm import Session, selectinload

from .. import models, schemas, support
from ..audit import record_audit_event
from ..auth import AdminIdentity, get_current_admin
from ..authz import require_restaurant_access
from ..database import get_db
from ..rate_limit import admin_rate_limiter
from ..roles import SUPPORT_MANAGE, SUPPORT_VIEW, RESTAURANT_ROLES, role_has_permission

router = APIRouter(prefix="/admin", tags=["Admin - Support"], dependencies=[Depends(admin_rate_limiter)])

PRIORITY_RANK = {"urgent": 0, "high": 1, "normal": 2, "low": 3}
TRANSCRIPT_LIMIT = 200


def _labels(db: Session, ids) -> dict:
    ids = {i for i in ids if i}
    if not ids:
        return {}
    return {u.id: (u.label or u.email or f"Staff #{u.id}")
            for u in db.query(models.AdminUser).filter(models.AdminUser.id.in_(ids)).all()}


def _summary(case: models.SupportCase, labels: dict) -> dict:
    return {
        "id": case.id, "reference": support.reference(case), "restaurant_id": case.restaurant_id,
        "channel": case.channel, "status": case.status, "priority": case.priority, "category": case.category,
        "subject": case.subject, "customer_name": case.customer_name, "customer_phone": case.customer_phone,
        "customer_email": case.customer_email, "assigned_admin_user_id": case.assigned_admin_user_id,
        "assigned_label": labels.get(case.assigned_admin_user_id), "version": case.version,
        "created_at": case.created_at, "updated_at": case.updated_at,
        "resolved_at": case.resolved_at, "closed_at": case.closed_at,
    }


def _detail(db: Session, case: models.SupportCase) -> schemas.SupportCaseDetailOut:
    db.refresh(case)
    labels = _labels(db, [case.assigned_admin_user_id]
                     + [m.author_admin_user_id for m in case.messages]
                     + [e.actor_admin_user_id for e in case.events]
                     + [int(v) for e in case.events if e.event_type == "assignment"
                        for v in (e.from_value, e.to_value) if v and v.isdigit()])
    transcript, window = [], None
    if case.conversation_id:
        transcript = [{"role": m.role, "content": m.content, "created_at": m.created_at}
                      for m in db.query(models.Message).filter_by(conversation_id=case.conversation_id)
                      .order_by(models.Message.created_at.asc(), models.Message.id.asc()).limit(TRANSCRIPT_LIMIT)]
        if case.channel == "whatsapp":
            window = support.whatsapp_window_open(db, case.conversation_id)
    events = []
    for e in case.events:
        from_value, to_value = e.from_value, e.to_value
        if e.event_type == "assignment":
            from_value = labels.get(int(from_value)) if from_value and from_value.isdigit() else None
            to_value = labels.get(int(to_value)) if to_value and to_value.isdigit() else None
        events.append({"event_type": e.event_type, "from_value": from_value, "to_value": to_value,
                       "actor_type": e.actor_type, "actor_label": labels.get(e.actor_admin_user_id),
                       "created_at": e.created_at})
    return schemas.SupportCaseDetailOut(
        **_summary(case, labels), initial_message=case.initial_message, conversation_id=case.conversation_id,
        messages=[{"id": m.id, "kind": m.kind, "body": m.body, "author_label": labels.get(m.author_admin_user_id),
                   "created_at": m.created_at, "delivery_status": m.delivery_status,
                   "delivery_channel": m.delivery_channel, "delivered_at": m.delivered_at} for m in case.messages],
        events=events, transcript=transcript, allowed_next=list(support.TRANSITIONS.get(case.status, ())),
        whatsapp_window_open=window,
    )


def _case_or_404(db: Session, restaurant_id: int, case_id: int) -> models.SupportCase:
    case = (db.query(models.SupportCase)
            .options(selectinload(models.SupportCase.messages), selectinload(models.SupportCase.events))
            .filter_by(id=case_id, restaurant_id=restaurant_id).first())
    if case is None:
        raise HTTPException(status_code=404, detail="Support case not found")
    return case


def _conflict(db: Session, error: support.CaseConflict):
    content = {"detail": str(error)}
    if error.case is not None:
        content["case"] = _detail(db, error.case).model_dump(mode="json")
    return JSONResponse(status_code=409, content=content)


def _check_version(case: models.SupportCase, expected: int):
    if case.version != expected:
        raise support.CaseConflict(
            "This case was changed by someone else. It has been reloaded — please check and try again.", case)


@router.get("/restaurant/{restaurant_id}/support/cases", response_model=List[schemas.SupportCaseSummaryOut])
def list_cases(
    restaurant_id: int,
    group: str = Query(default="active", pattern="^(active|done|all)$"),
    status: Optional[str] = Query(default=None, description="Comma-separated statuses (overrides group)."),
    priority: Optional[str] = None,
    category: Optional[str] = None,
    assigned: Optional[str] = Query(default=None, description="me, unassigned, or a staff id"),
    q: Optional[str] = Query(default=None, max_length=100),
    limit: int = Query(default=200, ge=1, le=500),
    db: Session = Depends(get_db),
    current_admin: AdminIdentity = Depends(get_current_admin),
):
    require_restaurant_access(restaurant_id, db, current_admin, permission=SUPPORT_VIEW)
    query = db.query(models.SupportCase).filter(models.SupportCase.restaurant_id == restaurant_id)
    if status:
        wanted = [s for s in status.split(",") if s]
        if any(s not in support.STATUSES for s in wanted):
            raise HTTPException(status_code=422, detail="Unknown status.")
        query = query.filter(models.SupportCase.status.in_(wanted))
    elif group == "active":
        query = query.filter(models.SupportCase.status.in_(support.OPEN_STATUSES))
    elif group == "done":
        query = query.filter(models.SupportCase.status.in_((support.RESOLVED, support.CLOSED)))
    if priority:
        if priority not in support.PRIORITIES:
            raise HTTPException(status_code=422, detail="Unknown priority.")
        query = query.filter(models.SupportCase.priority == priority)
    if category:
        query = query.filter(models.SupportCase.category == category)
    if assigned == "me":
        query = query.filter(models.SupportCase.assigned_admin_user_id == current_admin.admin_user_id)
    elif assigned == "unassigned":
        query = query.filter(models.SupportCase.assigned_admin_user_id.is_(None))
    elif assigned and assigned.isdigit():
        query = query.filter(models.SupportCase.assigned_admin_user_id == int(assigned))
    if q and q.strip():
        term = q.strip()
        ref = support.parse_reference(term) if term.upper().startswith("SC") else None
        like = f"%{term}%"
        conditions = [models.SupportCase.customer_name.ilike(like), models.SupportCase.customer_phone.ilike(like),
                      models.SupportCase.customer_email.ilike(like), models.SupportCase.subject.ilike(like),
                      models.SupportCase.initial_message.ilike(like)]
        if ref is not None:
            conditions.append(models.SupportCase.id == ref)
        query = query.filter(or_(*conditions))
    cases = query.order_by(models.SupportCase.updated_at.desc()).limit(limit).all()
    if group == "active" and not status:
        cases.sort(key=lambda c: (PRIORITY_RANK.get(c.priority, 9), c.created_at))
    labels = _labels(db, [c.assigned_admin_user_id for c in cases])
    return [_summary(c, labels) for c in cases]


@router.get("/restaurant/{restaurant_id}/support/cases/{case_id}", response_model=schemas.SupportCaseDetailOut)
def get_case(restaurant_id: int, case_id: int, db: Session = Depends(get_db),
             current_admin: AdminIdentity = Depends(get_current_admin)):
    require_restaurant_access(restaurant_id, db, current_admin, permission=SUPPORT_VIEW)
    return _detail(db, _case_or_404(db, restaurant_id, case_id))


@router.get("/restaurant/{restaurant_id}/support/staff", response_model=List[schemas.SupportStaffOut])
def assignable_staff(restaurant_id: int, db: Session = Depends(get_db),
                     current_admin: AdminIdentity = Depends(get_current_admin)):
    require_restaurant_access(restaurant_id, db, current_admin, permission=SUPPORT_VIEW)
    return [{"id": uid, "label": label} for uid, label in _assignable(db, restaurant_id).items()]


def _assignable(db: Session, restaurant_id: int) -> dict:
    roles = [r for r in RESTAURANT_ROLES if role_has_permission(r, SUPPORT_MANAGE)]
    rows = (db.query(models.AdminUser)
            .join(models.AdminRestaurantAccess, models.AdminRestaurantAccess.admin_user_id == models.AdminUser.id)
            .filter(models.AdminRestaurantAccess.restaurant_id == restaurant_id,
                    models.AdminRestaurantAccess.role.in_(roles), models.AdminUser.is_active.is_(True))
            .order_by(models.AdminUser.id).all())
    return {u.id: (u.label or u.email or f"Staff #{u.id}") for u in rows}


@router.post("/restaurant/{restaurant_id}/support/cases/{case_id}/status",
             response_model=schemas.SupportCaseDetailOut)
def change_case_status(restaurant_id: int, case_id: int, change: schemas.SupportStatusChange,
                       background_tasks: BackgroundTasks, db: Session = Depends(get_db),
                       current_admin: AdminIdentity = Depends(get_current_admin)):
    require_restaurant_access(restaurant_id, db, current_admin, permission=SUPPORT_MANAGE)
    case = _case_or_404(db, restaurant_id, case_id)
    from_status = case.status
    try:
        _check_version(case, change.expected_version)
        deliver = support.change_status(db, case, change.to_status, change.expected_version, current_admin)
    except support.CaseConflict as error:
        return _conflict(db, error)
    record_audit_event(db, "support.status_changed", actor=current_admin, restaurant_id=restaurant_id,
                       details={"case_id": case_id, "from_status": from_status, "to_status": change.to_status})
    db.commit()
    for message_id in deliver:
        background_tasks.add_task(support.deliver_message_task, message_id)
    return _detail(db, _case_or_404(db, restaurant_id, case_id))


@router.post("/restaurant/{restaurant_id}/support/cases/{case_id}/assign",
             response_model=schemas.SupportCaseDetailOut)
def assign_case(restaurant_id: int, case_id: int, change: schemas.SupportAssign, db: Session = Depends(get_db),
                current_admin: AdminIdentity = Depends(get_current_admin)):
    require_restaurant_access(restaurant_id, db, current_admin, permission=SUPPORT_MANAGE)
    case = _case_or_404(db, restaurant_id, case_id)
    if change.admin_user_id is not None and change.admin_user_id not in _assignable(db, restaurant_id):
        raise HTTPException(status_code=422, detail="That person can't be assigned support cases here.")
    try:
        _check_version(case, change.expected_version)
        support.assign(db, case, change.admin_user_id, change.expected_version, current_admin)
    except support.CaseConflict as error:
        return _conflict(db, error)
    record_audit_event(db, "support.assigned", actor=current_admin, restaurant_id=restaurant_id,
                       details={"case_id": case_id, "assigned_admin_user_id": change.admin_user_id})
    db.commit()
    return _detail(db, _case_or_404(db, restaurant_id, case_id))


@router.post("/restaurant/{restaurant_id}/support/cases/{case_id}/priority",
             response_model=schemas.SupportCaseDetailOut)
def change_case_priority(restaurant_id: int, case_id: int, change: schemas.SupportPriorityChange,
                         db: Session = Depends(get_db), current_admin: AdminIdentity = Depends(get_current_admin)):
    require_restaurant_access(restaurant_id, db, current_admin, permission=SUPPORT_MANAGE)
    case = _case_or_404(db, restaurant_id, case_id)
    try:
        _check_version(case, change.expected_version)
        support.set_priority(db, case, change.priority, change.expected_version, current_admin)
    except support.CaseConflict as error:
        return _conflict(db, error)
    record_audit_event(db, "support.priority_changed", actor=current_admin, restaurant_id=restaurant_id,
                       details={"case_id": case_id, "priority": change.priority})
    db.commit()
    return _detail(db, _case_or_404(db, restaurant_id, case_id))


@router.post("/restaurant/{restaurant_id}/support/cases/{case_id}/messages",
             response_model=schemas.SupportCaseDetailOut)
def add_case_message(restaurant_id: int, case_id: int, message: schemas.SupportMessageIn,
                     background_tasks: BackgroundTasks, db: Session = Depends(get_db),
                     current_admin: AdminIdentity = Depends(get_current_admin)):
    require_restaurant_access(restaurant_id, db, current_admin, permission=SUPPORT_MANAGE)
    case = _case_or_404(db, restaurant_id, case_id)
    if case.status == support.CLOSED and message.kind == support.KIND_REPLY:
        raise HTTPException(status_code=409, detail="This case is closed. Reopen isn't possible; start a new one.")
    saved = support.add_staff_message(db, case, message.kind, message.body.strip(), current_admin)
    record_audit_event(db, "support.reply_added" if message.kind == support.KIND_REPLY else "support.note_added",
                       actor=current_admin, restaurant_id=restaurant_id,
                       details={"case_id": case_id, "message_id": saved.id})
    db.commit()
    if message.kind == support.KIND_REPLY:
        background_tasks.add_task(support.deliver_message_task, saved.id)
    return _detail(db, _case_or_404(db, restaurant_id, case_id))
