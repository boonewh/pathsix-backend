"""My reports: one rep's own activity, pipeline and coverage (reports design R-3).

Any signed-in user reads their own numbers; an administrator may name any user
of the same company. Shared definitions (see app.services.reports):
- Ranges are whole local days in the viewer's time zone, both ends included.
- Activity is credited to whoever acted (activity_logs.user_id). Legacy
  interactions without a created row are not attributed to anyone.
- Pipeline, stale records, follow-ups due and coverage follow the current owner
  with the web pages' "mine" rule (assigned to the rep, or unassigned and
  entered by them), on live records only.
- Money is annualized: monthly x 12, yearly and one-time as is.
"""
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import and_, exists, func, or_, select

from app.constants import INTERACTION_TYPE_OPTIONS, LEAD_STATUS_OPTIONS
from app.models import ActivityLog, ActivityType, Client, FollowUpStatus, Interaction, Lead, Project, User
from app.services.access import (clients_owned_by_filter, leads_owned_by_filter, owned_by_rule,
                                 projects_owned_by_filter)
from app.services.base import TenantService
from app.utils.report_range import local_now, parse_zone
from app.utils.sales_activity_report import activity_events, build_report, selected_days

OPEN_LEAD_STATUSES = ("open", "qualified", "proposal")
OPEN_PROJECT_STATUSES = ("active", "pending")
MAX_TIMELINE_DAYS = 366
MOVEMENT_LIST_LIMIT = 50
FOLLOW_UP_DAYS = 7


def _status(column):
    return func.lower(func.trim(column))


def _annualize(worth, value_type):
    worth = float(worth or 0)
    return worth * 12 if (value_type or "one_time").lower() == "monthly" else worth


def _norm(value):
    return (value or "").strip().lower()


def _project_key(status):
    status = _norm(status)
    return "completed" if status == "won" else status


def _instant_iso(value):
    return value.isoformat() + "Z" if value is not None else None


def _wall_iso(value):
    return value.isoformat() if value is not None else None


class MyReportService(TenantService):
    def __init__(self, session, principal, timezone_name=None, user_id=None):
        super().__init__(session, principal)
        self.zone = parse_zone(timezone_name)
        self.subject = self._resolve_subject(user_id)

    # ---- subject and shared helpers ---------------------------------------------

    def _resolve_subject(self, user_id):
        """The principal's own user, or (admins only) another user of this company."""
        if user_id is None or user_id == "":
            requested = self.principal.user_id
        elif isinstance(user_id, bool):
            raise ValueError("Invalid user")
        elif isinstance(user_id, int):
            requested = user_id
        elif isinstance(user_id, str) and user_id.isdigit() and len(user_id) <= 10:
            requested = int(user_id)
        else:
            raise ValueError("Invalid user")
        if requested != self.principal.user_id and not self.principal.is_admin:
            raise PermissionError("You can only see your own reports")
        if not 1 <= requested <= 2147483647:
            raise ValueError("Invalid user")
        user = self._query(User).filter(User.id == requested).first()
        if user is None:
            raise ValueError("Unknown user")
        return user

    def _header(self):
        return {"user_id": self.subject.id, "email": self.subject.email, "timezone": self.zone.key}

    def _tracked_since(self):
        first = self.session.query(func.min(ActivityLog.timestamp)).filter(
            ActivityLog.tenant_id == self.principal.tenant_id, ActivityLog.change_field.isnot(None)).scalar()
        return _instant_iso(first)

    def _local_day(self, instant):
        """The viewer's calendar day of a naive UTC instant."""
        return instant.replace(tzinfo=timezone.utc).astimezone(self.zone).date()

    def _today(self):
        now = local_now(self.zone)
        return now.date(), now.replace(hour=0, minute=0, second=0, microsecond=0)

    def _to_utc(self, local):
        return local.replace(tzinfo=self.zone).astimezone(timezone.utc).replace(tzinfo=None)

    def _live_project(self):
        """The project and its client or lead are not trashed."""
        tenant_id = self.principal.tenant_id
        return and_(
            Project.deleted_at.is_(None),
            or_(Project.client_id.is_(None),
                Project.client.has(and_(Client.tenant_id == tenant_id, Client.deleted_at.is_(None)))),
            or_(Project.lead_id.is_(None),
                Project.lead.has(and_(Lead.tenant_id == tenant_id, Lead.deleted_at.is_(None)))),
        )

    def _converted(self):
        return exists(select(Client.id).where(
            Client.tenant_id == self.principal.tenant_id, Client.source_lead_id == Lead.id))

    def _my_live_projects(self):
        return and_(projects_owned_by_filter(self.principal.tenant_id, self.subject.id), self._live_project())

    def _change_rows(self, selected, fields, *conditions):
        return self._query(ActivityLog).filter(
            ActivityLog.change_field.in_(fields), *selected.instant(ActivityLog.timestamp), *conditions,
        ).order_by(ActivityLog.timestamp.desc(), ActivityLog.id.desc()).all()

    # ---- 1. activity ---------------------------------------------------------------

    def activity(self, start_date=None, end_date=None, page=1):
        self._pagination(page, 50)
        selected = selected_days(start_date, end_date, self.zone)
        if selected.start is None or selected.end is None:
            raise ValueError("A start and end date are required")
        days = (selected.end - selected.start).days + 1
        if days > MAX_TIMELINE_DAYS:
            raise ValueError("The range is limited to 366 days")
        tenant_id, subject = self.principal.tenant_id, self.subject.id
        base = build_report(self.session, tenant_id, start_date, end_date, subject, page, zone=self.zone)
        summary = next(row for row in base["users"] if row["user_id"] == subject)
        counts = {key: int(summary[key] or 0) for key in (
            "leads_created", "clients_created", "projects_created", "interactions",
            "edits", "deletions", "views", "total")}

        # Interactions by kind: the subject's created rows joined to the interaction.
        by_type = {kind: 0 for kind in INTERACTION_TYPE_OPTIONS}
        by_type["not_recorded"] = 0
        type_rows = self.session.query(Interaction.interaction_type, func.count(ActivityLog.id)).select_from(
            ActivityLog).outerjoin(Interaction, and_(
                Interaction.id == ActivityLog.entity_id, Interaction.tenant_id == tenant_id)).filter(
            ActivityLog.tenant_id == tenant_id, ActivityLog.user_id == subject,
            ActivityLog.action == ActivityType.created, ActivityLog.entity_type == "interaction",
            ActivityLog.change_field.is_(None), *selected.instant(ActivityLog.timestamp),
        ).group_by(Interaction.interaction_type).all()
        for kind, count in type_rows:
            key = kind if kind in by_type else "not_recorded"
            by_type[key] += count

        # Follow-up outcomes from the subject's change rows.
        follow_ups = {"completed_on_time": 0, "completed_late": 0, "rescheduled": 0, "contacted": 0}
        for row in self._change_rows(selected, ("followup_status", "follow_up"),
                                     ActivityLog.entity_type == "interaction", ActivityLog.user_id == subject):
            if row.change_field == "followup_status":
                if row.new_value == "completed":
                    on_time = row.due_at is None or self._local_day(row.timestamp) <= row.due_at.date()
                    follow_ups["completed_on_time" if on_time else "completed_late"] += 1
                elif row.new_value == "rescheduled":
                    follow_ups["rescheduled"] += 1
                elif row.new_value == "contacted":
                    follow_ups["contacted"] += 1
            elif row.old_value is not None:  # a due date moved (not first scheduled)
                follow_ups["rescheduled"] += 1

        # Stage moves by the subject (a record's first status is not a move).
        moves, outcome_projects, leads_lost = {}, {"completed": set(), "lost": set(), "cancelled": set()}, 0
        for row in self._change_rows(selected, ("lead_status", "project_status"), ActivityLog.user_id == subject,
                                     ActivityLog.old_value.isnot(None)):
            key = (row.change_field, row.old_value, row.new_value)
            moves[key] = moves.get(key, 0) + 1
            if row.change_field == "lead_status" and _norm(row.new_value) == "lost":
                leads_lost += 1
            elif row.change_field == "project_status":
                status = _project_key(row.new_value)
                if status in outcome_projects:
                    outcome_projects[status].add(row.entity_id)
        # Every outcome counts, but money is shown only for projects the subject
        # still owns: a reassigned project's current worth belongs to its new owner.
        project_ids = set().union(*outcome_projects.values())
        values = {}
        if project_ids:
            values = {row.id: _annualize(row.project_worth, row.value_type) for row in self._query(
                Project.id, Project.project_worth, Project.value_type).filter(
                Project.id.in_(sorted(project_ids)), self._my_live_projects())}

        def outcome(status):
            ids = outcome_projects[status]
            valued = [i for i in ids if i in values]
            return {"count": len(ids), "valued_count": len(valued),
                    "annualized_value": round(sum(values[i] for i in valued), 2)}

        conversion_date = func.coalesce(Client.converted_on, Client.created_at)
        leads_converted = self._query(func.count(Client.id)).filter(
            Client.tenant_id == tenant_id, Client.source_lead_id.isnot(None), Client.created_by == subject,
            *selected.instant(conversion_date)).scalar()

        # Timeline: the subject's events per local day (Python, portable).
        timeline = {selected.start + timedelta(days=n): 0 for n in range(days)}
        events = activity_events(tenant_id, selected, subject)
        for source, occurred_at in self.session.execute(select(events.c.source, events.c.occurred_at)):
            if occurred_at is None:
                continue
            day = occurred_at.date() if source == "legacy_interaction" else self._local_day(occurred_at)
            if day in timeline:
                timeline[day] += 1

        return {
            **self._header(),
            "tracked_since": self._tracked_since(),
            "range": selected.describe(),
            "counts": counts,
            "interactions_by_type": by_type,
            "follow_ups": follow_ups,
            "stage_moves": [{"field": f, "from": old, "to": new, "count": n}
                            for (f, old, new), n in sorted(moves.items(), key=lambda item: tuple(
                                (value is None, value or "") for value in item[0]))],
            "leads_lost": leads_lost,
            "leads_converted": leads_converted,
            "projects_won": outcome("completed"),
            "projects_lost": outcome("lost"),
            "projects_cancelled": outcome("cancelled"),
            "value_basis": "annualized",
            "timeline": [{"date": day.isoformat(), "count": n} for day, n in timeline.items()],
            "events": base["events"],
            "total": base["total"],
            "page": base["page"],
            "per_page": base["per_page"],
        }

    # ---- 2. pipeline ---------------------------------------------------------------

    def pipeline(self, start_date=None, end_date=None, stale_days=14):
        if type(stale_days) is not int or not 1 <= stale_days <= 365:
            raise ValueError("Invalid stale days")
        selected = selected_days(start_date, end_date, self.zone)
        tenant_id, subject = self.principal.tenant_id, self.subject.id
        today, today_start = self._today()

        lead_last = select(Interaction.lead_id.label("record_id"),
                           func.max(Interaction.contact_date).label("last")).where(
            Interaction.tenant_id == tenant_id, Interaction.lead_id.isnot(None)).group_by(
            Interaction.lead_id).subquery()
        leads = self.session.query(Lead.id, Lead.name, Lead.lead_status, Lead.created_at, lead_last.c.last).outerjoin(
            lead_last, lead_last.c.record_id == Lead.id).filter(
            leads_owned_by_filter(tenant_id, subject), ~self._converted(),
            _status(Lead.lead_status).in_(OPEN_LEAD_STATUSES)).all()
        project_last = select(Interaction.project_id.label("record_id"),
                              func.max(Interaction.contact_date).label("last")).where(
            Interaction.tenant_id == tenant_id, Interaction.project_id.isnot(None)).group_by(
            Interaction.project_id).subquery()
        projects = self.session.query(
            Project.id, Project.project_name, Project.project_status, Project.project_worth, Project.value_type,
            Project.created_at, project_last.c.last).outerjoin(
            project_last, project_last.c.record_id == Project.id).filter(
            self._my_live_projects(), _status(Project.project_status).in_(OPEN_PROJECT_STATUSES)).all()

        lead_counts = {status: 0 for status in OPEN_LEAD_STATUSES}
        for row in leads:
            lead_counts[_norm(row.lead_status)] += 1
        project_totals = {status: {"status": status, "count": 0, "annualized_value": 0.0}
                          for status in OPEN_PROJECT_STATUSES}
        for row in projects:
            entry = project_totals[_norm(row.project_status)]
            entry["count"] += 1
            entry["annualized_value"] += _annualize(row.project_worth, row.value_type)
        for entry in project_totals.values():
            entry["annualized_value"] = round(entry["annualized_value"], 2)

        # Stale: no interaction since local today minus stale_days.
        threshold = today_start - timedelta(days=stale_days)
        threshold_utc = self._to_utc(threshold)
        stale = []
        for kind, rows in (("lead", leads), ("project", projects)):
            for row in rows:
                if row.last is not None:
                    if row.last >= threshold:
                        continue
                    reference = row.last.date()
                elif row.created_at is not None:
                    if row.created_at >= threshold_utc:
                        continue
                    reference = self._local_day(row.created_at)
                else:
                    reference = None
                stale.append({
                    "type": kind, "id": row.id,
                    "name": row.name if kind == "lead" else row.project_name,
                    "status": _norm(row.lead_status if kind == "lead" else row.project_status),
                    "last_interaction": _wall_iso(row.last),
                    "days_since": (today - reference).days if reference else None,
                    "_sort": reference or date.min,
                })
        stale.sort(key=lambda item: (item["_sort"], item["type"], item["id"]))
        for item in stale:
            del item["_sort"]

        # Movement: status changes in the period, by anyone, on records the subject
        # owns now. Converted leads are trashed by conversion but still count.
        my_leads = select(Lead.id).where(Lead.tenant_id == tenant_id, owned_by_rule(Lead, subject),
                                         or_(Lead.deleted_at.is_(None), self._converted()))
        my_projects = select(Project.id).where(self._my_live_projects())
        rows = self._change_rows(selected, ("lead_status", "project_status"), ActivityLog.old_value.isnot(None),
                                 or_(and_(ActivityLog.change_field == "lead_status",
                                          ActivityLog.entity_type == "lead", ActivityLog.entity_id.in_(my_leads)),
                                     and_(ActivityLog.change_field == "project_status",
                                          ActivityLog.entity_type == "project",
                                          ActivityLog.entity_id.in_(my_projects))))
        # A lead is won when it is converted (a client was made from it), in the
        # period of its conversion date (the first client's coalesce(converted_on,
        # created_at)); a status of "won" alone is not a win. The total and the
        # listed conversions come from the same records.
        first_clients = {}
        for client in self.session.query(
                Client.id, Client.source_lead_id, Client.converted_on, Client.created_at, Client.created_by).filter(
                Client.tenant_id == tenant_id, Client.source_lead_id.in_(select(Lead.id).where(
                    Lead.tenant_id == tenant_id, owned_by_rule(Lead, subject)))):
            at = client.converted_on or client.created_at
            if at is None:
                continue
            current = first_clients.get(client.source_lead_id)
            if current is None or (at, client.id) < (current[0], current[1]):
                first_clients[client.source_lead_id] = (at, client.id, client.created_by)
        conversions = {lead_id: value for lead_id, value in first_clients.items()
                       if (selected.start is None or value[0] >= selected.utc_start)
                       and (selected.end is None or value[0] < selected.utc_end)}
        lead_names = dict(self._query(Lead.id, Lead.name).filter(
            Lead.tenant_id == tenant_id, Lead.id.in_(sorted(conversions)))) if conversions else {}
        actors = {row.user_id for row in rows} | {value[2] for value in conversions.values()}
        emails = {u.id: u.email for u in self._query(User.id, User.email).filter(
            User.id.in_(sorted(actors)))} if actors else {}

        movement = {"forward": 0, "back": 0, "won": len(conversions), "lost": 0}
        entries, prior_status = [], {}
        for row in rows:
            direction = self._direction(row.change_field, row.old_value, row.new_value)
            if row.change_field == "lead_status" and direction == "won":
                conversion = conversions.get(row.entity_id)
                if (conversion is not None and row.user_id == conversion[2]
                        and abs((row.timestamp - conversion[0]).total_seconds()) <= 5):
                    # The status row written by the conversion itself (same lead, same actor,
                    # within seconds): listed once, as the conversion.
                    prior_status[row.entity_id] = row.old_value
                    continue
                direction = "marked_won"  # listed, never counted
            if direction in movement:
                movement[direction] += 1
            entries.append(((row.timestamp, 0, row.id), {
                "record_type": row.entity_type, "record_id": row.entity_id, "record_name": row.description,
                "from": row.old_value, "to": row.new_value, "direction": direction,
                "actor_email": emails.get(row.user_id), "occurred_at": _instant_iso(row.timestamp)}))
        for lead_id, (at, client_id, created_by) in conversions.items():
            entries.append(((at, 1, client_id), {
                "record_type": "lead", "record_id": lead_id, "record_name": lead_names.get(lead_id),
                "from": prior_status.get(lead_id), "to": "converted", "direction": "converted",
                "actor_email": emails.get(created_by), "occurred_at": _instant_iso(at)}))
        entries.sort(key=lambda entry: entry[0], reverse=True)
        moves = [item for _, item in entries[:MOVEMENT_LIST_LIMIT]]

        due_items, overdue_items = self._follow_ups(today_start)
        return {
            **self._header(),
            "tracked_since": self._tracked_since(),
            "as_of": today.isoformat(),
            "range": selected.describe(),
            "value_basis": "annualized",
            "open_leads_by_stage": [{"status": s, "count": lead_counts[s]} for s in LEAD_STATUS_OPTIONS
                                    if s in lead_counts],
            "open_projects_by_status": list(project_totals.values()),
            "movement": {**movement, "items": moves},
            "stale_days": stale_days,
            "stale": stale,
            "follow_ups_due": due_items,
            "follow_ups_overdue": overdue_items,
        }

    @staticmethod
    def _direction(field, old, new):
        old, new = _norm(old), _norm(new)
        if field == "lead_status":
            if new == "won":
                return "won"
            if new == "lost":
                return "lost"
            if old in LEAD_STATUS_OPTIONS and new in LEAD_STATUS_OPTIONS:
                return "forward" if LEAD_STATUS_OPTIONS.index(new) > LEAD_STATUS_OPTIONS.index(old) else "back"
            return "other"
        old, new = _project_key(old), _project_key(new)
        if new == "completed":
            return "won"
        if new in ("lost", "cancelled"):
            return "lost"
        if (old, new) == ("pending", "active"):
            return "forward"
        if (old, new) == ("active", "pending"):
            return "back"
        return "other"

    def _follow_ups(self, today_start):
        """Pending follow-ups on the subject's live records: next 7 local days
        (today included), and overdue (before today)."""
        tenant_id, subject = self.principal.tenant_id, self.subject.id
        mine = or_(
            and_(Interaction.lead_id.isnot(None),
                 Interaction.lead_id.in_(select(Lead.id).where(leads_owned_by_filter(tenant_id, subject)))),
            and_(Interaction.client_id.isnot(None),
                 Interaction.client_id.in_(select(Client.id).where(clients_owned_by_filter(tenant_id, subject)))),
            and_(Interaction.project_id.isnot(None),
                 Interaction.project_id.in_(select(Project.id).where(self._my_live_projects()))),
        )
        rows = self._query(
            Interaction.id, Interaction.summary, Interaction.follow_up, Interaction.interaction_type,
            Interaction.lead_id, Interaction.client_id, Interaction.project_id,
        ).filter(
            Interaction.follow_up.isnot(None),
            Interaction.follow_up < today_start + timedelta(days=FOLLOW_UP_DAYS),
            Interaction.followup_status == FollowUpStatus.pending,
            mine,
        ).order_by(Interaction.follow_up.asc(), Interaction.id.asc()).all()
        names = {}
        for kind, model, column, name in (("lead", Lead, "lead_id", Lead.name),
                                          ("client", Client, "client_id", Client.name),
                                          ("project", Project, "project_id", Project.project_name)):
            ids = {getattr(row, column) for row in rows} - {None}
            if ids:
                names[kind] = dict(self._query(model.id, name).filter(model.id.in_(sorted(ids))).all())
        due, overdue = [], []
        for row in rows:
            kind, parent_id = next((k, getattr(row, c)) for k, c in (
                ("lead", "lead_id"), ("client", "client_id"), ("project", "project_id")) if getattr(row, c))
            item = {"interaction_id": row.id, "summary": row.summary, "follow_up": _wall_iso(row.follow_up),
                    "interaction_type": row.interaction_type, "parent_type": kind, "parent_id": parent_id,
                    "parent_name": names.get(kind, {}).get(parent_id)}
            (overdue if row.follow_up < today_start else due).append(item)
        return due, overdue

    # ---- 3. coverage ---------------------------------------------------------------

    def coverage(self):
        tenant_id, subject = self.principal.tenant_id, self.subject.id
        today, _ = self._today()
        clients = self.session.query(Client.id, Client.name).filter(
            clients_owned_by_filter(tenant_id, subject)).all()
        ids = [row.id for row in clients]
        last = {}
        if ids:
            direct = self.session.execute(select(Interaction.client_id, func.max(Interaction.contact_date)).where(
                Interaction.tenant_id == tenant_id, Interaction.client_id.in_(ids)).group_by(Interaction.client_id))
            via_projects = self.session.execute(
                select(Project.client_id, func.max(Interaction.contact_date)).select_from(Interaction).join(
                    Project, Interaction.project_id == Project.id).where(
                    Interaction.tenant_id == tenant_id, Project.tenant_id == tenant_id,
                    Project.deleted_at.is_(None), Project.client_id.in_(ids)).group_by(Project.client_id))
            for client_id, value in list(direct) + list(via_projects):
                if value is not None and (last.get(client_id) is None or value > last[client_id]):
                    last[client_id] = value
        buckets = {"days_30_59": 0, "days_60_89": 0, "days_90_plus": 0, "never": 0}
        items = []
        for row in clients:
            value = last.get(row.id)
            if value is None:
                buckets["never"] += 1
                days = None
            else:
                days = (today - value.date()).days
                if days < 30:
                    continue
                buckets["days_30_59" if days < 60 else "days_60_89" if days < 90 else "days_90_plus"] += 1
            items.append((value is not None, value or datetime.min, row.id, {
                "client_id": row.id, "name": row.name, "last_interaction": _wall_iso(value), "days_since": days}))
        # Never contacted first, then oldest contact first.
        items = [item for *_, item in sorted(items, key=lambda entry: entry[:3])]
        return {
            **self._header(),
            "as_of": today.isoformat(),
            "total_clients": len(clients),
            "buckets": buckets,
            "clients": items,
        }
