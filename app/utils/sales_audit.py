"""Transactional attribution for CRM record changes (never infer an actor from assignment).

Besides one row per created, edited or deleted record, tracked field changes are
recorded as their own "edited" rows with change_field, old_value and new_value
(reports design R-2): lead and project status, lead/client/project assignee, and
follow-up outcomes. They are written in the same transaction as the change, for
every ORM write that carries a principal: web, AI connector and mobile.

Coverage boundary: writes that bypass ORM mapper events are not recorded. In this
codebase those are bulk soft-deletes (logged separately as deletions), project
archive metadata, operational repair and seed scripts, and database restores.
"""
from datetime import datetime
from quart import has_request_context, request
from sqlalchemy import event, inspect
from sqlalchemy.orm import object_session
from app.models import ActivityLog, ActivityType, Lead, Client, Project, Interaction, Contact, Account, Subscription, File


TRACKED_FIELDS = {
    Lead: ("lead_status", "assigned_to"),
    Client: ("assigned_to",),
    Project: ("project_status", "assigned_to"),
}
STATUS_FIELDS = {"lead_status", "project_status", "followup_status"}


def _actor(target):
    session = object_session(target)
    principal = session.info.get('principal') if session is not None else None
    if principal is None and has_request_context():
        principal = getattr(request, 'principal', None)
    actor = principal or (getattr(request, "user", None) if has_request_context() else None)
    if actor is None or actor.tenant_id != target.tenant_id:
        return None, None
    return actor, (principal.user_id if principal else actor.id)


def _as_text(field, value):
    if value is None:
        return None
    if hasattr(value, "value"):  # enums
        value = value.value
    if isinstance(value, datetime):
        return value.isoformat()
    value = str(value).strip()
    if field in STATUS_FIELDS:
        value = value.lower()
    return value[:64] or None


def _prior(history):
    return history.deleted[0] if history.deleted else None


def record_field_changes(mapper, connection, target, inserted=False):
    """Write one change row per tracked field that really changed in this flush."""
    actor, user_id = _actor(target)
    if actor is None:
        return
    state = inspect(target)
    rows = []
    if isinstance(target, Interaction):
        if inserted:
            return  # scheduling a follow-up is not an outcome
        status, due = state.attrs.followup_status.history, state.attrs.follow_up.history
        old_status = _as_text("followup_status", _prior(status)) if status.has_changes() else None
        new_status = _as_text("followup_status", target.followup_status)
        status_changed = status.has_changes() and old_status != new_status
        due_changed = due.has_changes() and _prior(due) != target.follow_up
        prior_due = _prior(due) if due_changed else target.follow_up
        # One row per mutation: a status change (completed, rescheduled...) wins
        # over a date move made in the same save.
        if status_changed:
            rows.append(("followup_status", old_status, new_status, prior_due))
        elif due_changed:
            rows.append(("follow_up", _as_text("follow_up", prior_due),
                         _as_text("follow_up", target.follow_up), prior_due))
    else:
        for field in TRACKED_FIELDS.get(type(target), ()):
            new = _as_text(field, getattr(target, field))
            if inserted:
                if new is not None:
                    rows.append((field, None, new, None))
                continue
            history = state.attrs[field].history
            if not history.has_changes():
                continue
            old = _as_text(field, _prior(history))
            if old != new:
                rows.append((field, old, new, None))
    if not rows:
        return
    name = _record_name(target, mapper)
    now = datetime.utcnow()
    connection.execute(ActivityLog.__table__.insert(), [dict(
        tenant_id=actor.tenant_id, user_id=user_id, action=ActivityType.edited,
        entity_type=mapper.class_.__name__.lower(), entity_id=target.id, timestamp=now,
        description=name, change_field=field, old_value=old, new_value=new, due_at=due_at,
    ) for field, old, new, due_at in rows])


def _record_name(target, mapper):
    name = next((getattr(target, key, None) for key in
                 ("name", "project_name", "account_name", "plan_name", "filename", "summary", "first_name")
                 if getattr(target, key, None)), None)
    return name or f"{mapper.class_.__name__} #{target.id}"


def record_change(mapper, connection, target, action):
    actor, user_id = _actor(target)
    if actor is None:
        return
    if action == ActivityType.edited and not any(
        inspect(target).attrs[attr.key].history.has_changes() for attr in mapper.column_attrs
    ):
        return
    connection.execute(ActivityLog.__table__.insert().values(
        tenant_id=actor.tenant_id, user_id=user_id, action=action,
        entity_type=mapper.class_.__name__.lower(), entity_id=target.id,
        timestamp=datetime.utcnow(), description=_record_name(target, mapper),
    ))


def created(mapper, connection, target):
    record_change(mapper, connection, target, ActivityType.created)
    record_field_changes(mapper, connection, target, inserted=True)


def edited(mapper, connection, target):
    state = inspect(target)
    soft_deleted = hasattr(target, "deleted_at") and state.attrs.deleted_at.history.has_changes() and target.deleted_at is not None
    record_change(mapper, connection, target, ActivityType.deleted if soft_deleted else ActivityType.edited)
    # Independent of that classification: conversion marks the lead won and
    # trashes it in one flush, and the stage change must still be recorded.
    record_field_changes(mapper, connection, target)


def log_bulk_deletion(session, query):
    for target in query.all():
        record_change(inspect(target).mapper, session.connection(), target, ActivityType.deleted)


def deleted(mapper, connection, target):
    record_change(mapper, connection, target, ActivityType.deleted)


def register_sales_audit():
    for model in (Lead, Client, Project, Interaction, Contact, Account, Subscription, File):
        for event_name, handler in (("after_insert", created), ("after_update", edited), ("after_delete", deleted)):
            if not event.contains(model, event_name, handler):
                event.listen(model, event_name, handler)
