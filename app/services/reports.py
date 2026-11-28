"""Admin reporting with explicit tenant context and caller-owned sessions.

Read methods do not commit or record views. Adapters authenticate a fresh Principal
and parse HTTP parameters; this service authorizes access without HTTP globals.

Shared definitions (owner-approved reports design, 2026-11-28):
- Date ranges are whole days in the viewer's time zone, both ends included
  (app.utils.report_range).
- A lead is converted when a client was made from it (Client.source_lead_id).
  A status of "won" alone is not a conversion.
- A project is won when its status is completed ("won" is accepted as the same).
- Money is annualized before it is added: monthly x 12, yearly and one-time as is.
- "Current" figures (forecast, renewals, follow-ups, and MRR on its as-of day)
  ignore trashed records
  and records whose client or lead is trashed. "In this period" figures keep
  history.
"""
from datetime import timedelta
from sqlalchemy import func, and_, or_, case, distinct, exists, select
from sqlalchemy.orm import with_loader_criteria
from app.models import Lead, Project, Client, Interaction, User, ActivityLog, Subscription
from app.services.access import projects_owned_by_filter
from app.services.base import TenantService
from app.utils.report_range import local_now, parse_zone, report_range
from app.utils.sales_activity_report import build_report

# Forecast weights by project status. "Active" means still a prospect by default
# (owner, 2026-11-28); pending and cancelled are not counted.
FORECAST_WEIGHTS = {"active": 0.3, "pending": 0.0, "completed": 1.0, "cancelled": 0.0, "lost": 0.0}
WON_PROJECT_STATUSES = ("completed", "won")
OPEN_LEAD_STATUSES = ("open", "qualified", "proposal")
RENEWAL_CYCLES = {None: ("monthly", "yearly"), "": ("monthly", "yearly"), "all": ("monthly", "yearly"),
                  "monthly": ("monthly",), "yearly": ("yearly",)}


def _status(column):
    return func.lower(func.trim(column))


def _annualized(worth_column, value_type_column):
    return case((func.lower(value_type_column) == "monthly", worth_column * 12), else_=worth_column)


def _annualize(worth, value_type):
    worth = float(worth or 0)
    return worth * 12 if (value_type or "one_time").lower() == "monthly" else worth


def _project_status_key(status):
    status = (status or "").strip().lower()
    return "completed" if status == "won" else status


class ReportService(TenantService):
    def __init__(self, session, principal, timezone_name=None):
        super().__init__(session, principal)
        self._require_admin()
        self.zone = parse_zone(timezone_name)

    def _query(self, *entities):
        # Scope the root in WHERE and joined models in their JOIN conditions.
        # Filtering every selected model in WHERE would turn outer joins into
        # inner joins, dropping client-only or lead-only interaction rows.
        root = self.session.query(*entities).column_descriptions[0]["entity"]
        tenant_id = self.principal.tenant_id
        # Historical reports may include deleted parents, but never malformed or
        # cross-tenant links. Keep these predicates on joins as well as root reads.
        valid_project = or_(
            and_(Project.client_id.is_(None), Project.lead_id.is_(None)),
            and_(Project.lead_id.is_(None), Project.client.has(Client.tenant_id == tenant_id)),
            and_(Project.client_id.is_(None), Project.lead.has(Lead.tenant_id == tenant_id)),
        )
        valid_interaction = or_(
            and_(Interaction.lead_id.is_(None), Interaction.project_id.is_(None),
                 Interaction.client.has(Client.tenant_id == tenant_id)),
            and_(Interaction.client_id.is_(None), Interaction.project_id.is_(None),
                 Interaction.lead.has(Lead.tenant_id == tenant_id)),
            and_(Interaction.client_id.is_(None), Interaction.lead_id.is_(None),
                 Interaction.project.has(and_(Project.tenant_id == tenant_id, valid_project))),
        )
        return super()._query(root).with_entities(*entities).options(
            with_loader_criteria(Project, valid_project, include_aliases=True),
            with_loader_criteria(Interaction, valid_interaction, include_aliases=True),
            with_loader_criteria(Subscription, Subscription.client.has(Client.tenant_id == tenant_id),
                                 include_aliases=True),
        )

    # ---- shared definitions -------------------------------------------------

    def _range(self, start, end):
        return report_range(start, end, self.zone)

    @staticmethod
    def _bounded_integer(value, name, lower=1, upper=3650):
        if type(value) is not int or not lower <= value <= upper:
            raise ValueError(f"Invalid {name}")

    def _converted(self):
        """A client was made from this lead (live or trashed: it happened)."""
        return exists(select(Client.id).where(
            Client.tenant_id == self.principal.tenant_id, Client.source_lead_id == Lead.id))

    def _conversion_date(self):
        """When the first client was made from the lead. Lead.converted_on is not
        used: it is stamped when the status becomes won, which can be earlier."""
        return select(func.min(func.coalesce(Client.converted_on, Client.created_at))).where(
            Client.tenant_id == self.principal.tenant_id,
            Client.source_lead_id == Lead.id).scalar_subquery()

    def _lead_set(self, selected):
        """Leads created in the period: live ones, plus converted ones (conversion
        trashes the lead, but the lead still counts)."""
        return [Lead.tenant_id == self.principal.tenant_id,
                or_(Lead.deleted_at.is_(None), self._converted()),
                *selected.instant(Lead.created_at)]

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

    def _live_interaction(self):
        """The interaction's client, lead or project is not trashed."""
        tenant_id = self.principal.tenant_id
        return or_(
            and_(Interaction.client_id.isnot(None),
                 Interaction.client.has(and_(Client.tenant_id == tenant_id, Client.deleted_at.is_(None)))),
            and_(Interaction.lead_id.isnot(None),
                 Interaction.lead.has(and_(Lead.tenant_id == tenant_id, Lead.deleted_at.is_(None)))),
            and_(Interaction.project_id.isnot(None), Interaction.project.has(self._live_project())),
        )

    def _live_subscription(self):
        return Subscription.client.has(and_(
            Client.tenant_id == self.principal.tenant_id, Client.deleted_at.is_(None)))

    def _user_filter(self, user_id):
        """A rep filter. A user from another company matches nothing (returns 0,
        which no row can have) rather than attributing rows by a foreign id."""
        if user_id is None:
            return None
        self._bounded_integer(user_id, "user", upper=2147483647)
        known = self._query(User.id).filter(User.id == user_id).first()
        return user_id if known else 0

    def _today(self):
        """The viewer's date and its midnight, read once per report."""
        now = local_now(self.zone)
        return now.date(), now.replace(hour=0, minute=0, second=0, microsecond=0)

    # ---- reports -------------------------------------------------------------

    def sales_activity_report(self, start_date=None, end_date=None, user_id=None, page=1):
        self._pagination(page, 50)
        self._user_filter(user_id)
        return build_report(self.session, self.principal.tenant_id, start_date, end_date, user_id, page,
                            zone=self.zone)

    def get_reports(self, start_date=None, end_date=None):
        selected = self._range(start_date, end_date)
        tenant_id = self.principal.tenant_id
        lead_filters = self._lead_set(selected)
        project_filters = [Project.tenant_id == tenant_id, Project.deleted_at.is_(None),
                           *selected.instant(Project.created_at)]
        won = _status(Project.project_status).in_(WON_PROJECT_STATUSES)
        total_leads = self._query(func.count(Lead.id)).filter(*lead_filters).scalar()
        converted_leads = self._query(func.count(Lead.id)).filter(*lead_filters, self._converted()).scalar()
        total_projects = self._query(func.count(Project.id)).filter(*project_filters).scalar()
        won_projects = self._query(func.count(Project.id)).filter(*project_filters, won).scalar()
        lost_projects = self._query(func.count(Project.id)).filter(
            *project_filters, _status(Project.project_status) == "lost").scalar()
        total_won_value = self._query(func.coalesce(func.sum(
            _annualized(Project.project_worth, Project.value_type)), 0)).filter(*project_filters, won).scalar()
        return {
            "lead_count": total_leads,
            "converted_leads": converted_leads,
            "project_count": total_projects,
            "won_projects": won_projects,
            "lost_projects": lost_projects,
            "total_won_value": round(float(total_won_value), 2),
            "value_basis": "annualized",
            "scope": "created_in_period",
            "range": selected.describe(),
        }

    def sales_pipeline(self, start_date=None, end_date=None, user_filter=None):
        """Leads and projects created in the period, grouped by their current status."""
        selected = self._range(start_date, end_date)
        user_filter = self._user_filter(user_filter)
        tenant_id = self.principal.tenant_id
        lead_filters = self._lead_set(selected)
        project_filters = [Project.tenant_id == tenant_id, Project.deleted_at.is_(None),
                           *selected.instant(Project.created_at)]
        if user_filter is not None:
            lead_filters.append(Lead.assigned_to == user_filter)
            project_filters.append(projects_owned_by_filter(tenant_id, user_filter))
        lead_status = _status(Lead.lead_status)
        lead_pipeline = self._query(lead_status.label("status"), func.count(Lead.id).label("count")).filter(
            *lead_filters).group_by(lead_status).all()
        rows = self._query(Project.project_status, Project.value_type, Project.project_worth).filter(
            *project_filters).all()
        projects = {}
        for row in rows:
            status = _project_status_key(row.project_status)
            entry = projects.setdefault(status, {"status": status, "count": 0, "total_value": 0.0,
                                                 "annualized_value": 0.0, "by_value_type": {}})
            worth = float(row.project_worth or 0)
            value_type = (row.value_type or "one_time").lower()
            entry["count"] += 1
            entry["total_value"] += worth
            entry["annualized_value"] += _annualize(worth, value_type)
            by_type = entry["by_value_type"].setdefault(value_type, {"count": 0, "total_value": 0.0})
            by_type["count"] += 1
            by_type["total_value"] += worth
        for entry in projects.values():
            entry["total_value"] = round(entry["total_value"], 2)
            entry["annualized_value"] = round(entry["annualized_value"], 2)
            for by_type in entry["by_value_type"].values():
                by_type["total_value"] = round(by_type["total_value"], 2)
        return {
            "leads": [{"status": row.status or "unknown", "count": row.count} for row in lead_pipeline],
            "projects": sorted(projects.values(), key=lambda item: item["status"]),
            "value_basis": "annualized",
            "scope": "created_in_period",
            "range": selected.describe(),
        }

    def lead_source_report(self, start_date=None, end_date=None):
        selected = self._range(start_date, end_date)
        source = func.coalesce(func.nullif(func.trim(Lead.lead_source), ""), "Unknown")
        results = self._query(
            source.label("source"),
            func.count(Lead.id).label("total_leads"),
            func.sum(case((self._converted(), 1), else_=0)).label("converted"),
            func.sum(case((_status(Lead.lead_status) == "qualified", 1), else_=0)).label("qualified"),
        ).filter(*self._lead_set(selected)).group_by(source).all()
        return {
            "sources": [{
                "source": row.source,
                "total_leads": row.total_leads,
                "converted": int(row.converted or 0),
                "qualified": int(row.qualified or 0),
                "conversion_rate": round(((row.converted or 0) / row.total_leads * 100), 2) if row.total_leads > 0 else 0,
            } for row in results],
            "scope": "created_in_period",
            "range": selected.describe(),
        }

    def conversion_rate_report(self, start_date=None, end_date=None):
        """Of the leads created in the period, how many have been converted to a client."""
        selected = self._range(start_date, end_date)
        filters = self._lead_set(selected)
        converted = self._converted()
        total_leads = self._query(func.count(Lead.id)).filter(*filters).scalar()
        converted_leads = self._query(func.count(Lead.id)).filter(*filters, converted).scalar()
        overall_rate = round((converted_leads / total_leads * 100), 2) if total_leads > 0 else 0
        user_stats = self._query(
            Lead.assigned_to, User.email,
            func.count(Lead.id).label("total"),
            func.sum(case((converted, 1), else_=0)).label("converted"),
        ).join(User, Lead.assigned_to == User.id).filter(*filters).group_by(Lead.assigned_to, User.email).all()
        by_user = [{
            "user_id": row.assigned_to,
            "user_email": row.email,
            "total_leads": row.total,
            "converted": int(row.converted or 0),
            "conversion_rate": round(((row.converted or 0) / row.total * 100), 2) if row.total > 0 else 0,
        } for row in user_stats]
        # Include unassigned leads so totals add up
        unassigned_total = self._query(func.count(Lead.id)).filter(*filters, Lead.assigned_to.is_(None)).scalar() or 0
        unassigned_converted = self._query(func.count(Lead.id)).filter(
            *filters, Lead.assigned_to.is_(None), converted).scalar() or 0
        if unassigned_total > 0:
            by_user.append({
                "user_id": None,
                "user_email": "Unassigned",
                "total_leads": unassigned_total,
                "converted": unassigned_converted,
                "conversion_rate": round((unassigned_converted / unassigned_total * 100), 2),
            })
        conversion_date = self._conversion_date()
        if self.session.get_bind().dialect.name == "postgresql":
            elapsed = func.extract("epoch", conversion_date - Lead.created_at) / 86400
        else:
            elapsed = func.julianday(conversion_date) - func.julianday(Lead.created_at)
        avg_days = self._query(func.avg(elapsed)).filter(*filters, converted).scalar()
        return {
            "overall": {
                "total_leads": total_leads,
                "converted_leads": converted_leads,
                "conversion_rate": overall_rate,
                "avg_days_to_convert": round(float(avg_days), 1) if avg_days is not None else None,
            },
            "by_user": by_user,
            "scope": "created_in_period",
            "range": selected.describe(),
        }

    def revenue_by_client(self, start_date=None, end_date=None, limit=50):
        """Live clients ranked by the annualized value of won plus active projects
        created in the period."""
        selected = self._range(start_date, end_date)
        self._bounded_integer(limit, "limit", upper=200)
        tenant_id = self.principal.tenant_id
        rows = self._query(
            Client.id, Client.name, Project.project_status, Project.value_type, Project.project_worth,
        ).join(Project, Client.id == Project.client_id).filter(
            Client.deleted_at.is_(None), Project.tenant_id == tenant_id, Project.deleted_at.is_(None),
            *selected.instant(Project.created_at),
        ).all()
        clients = {}
        for row in rows:
            entry = clients.setdefault(row.id, {
                "client_id": row.id, "client_name": row.name, "project_count": 0,
                "won_value": 0.0, "active_value": 0.0, "pending_value": 0.0, "total_value": 0.0,
                "value_type_breakdown": {}, "mrr": 0.0,
            })
            status = _project_status_key(row.project_status)
            value_type = (row.value_type or "one_time").lower()
            worth = float(row.project_worth or 0)
            annualized = _annualize(worth, value_type)
            entry["project_count"] += 1
            entry["total_value"] += annualized
            if status == "completed":
                entry["won_value"] += annualized
                breakdown = entry["value_type_breakdown"]
                breakdown[value_type] = breakdown.get(value_type, 0.0) + worth
                if value_type == "monthly":
                    entry["mrr"] += worth
                elif value_type == "yearly":
                    entry["mrr"] += worth / 12
            elif status == "active":
                entry["active_value"] += annualized
            elif status == "pending":
                entry["pending_value"] += annualized
        ranked = sorted(clients.values(),
                        key=lambda c: (-(c["won_value"] + c["active_value"]), c["client_name"] or "", c["client_id"]))
        for entry in ranked:
            for key in ("won_value", "active_value", "pending_value", "total_value", "mrr"):
                entry[key] = round(entry[key], 2)
            entry["value_type_breakdown"] = {k: round(v, 2) for k, v in entry["value_type_breakdown"].items()}
        return {
            "clients": ranked[:limit],
            "value_basis": "annualized",
            "scope": "created_in_period",
            "range": selected.describe(),
        }

    def user_activity_report(self, start_date=None, end_date=None):
        selected = self._range(start_date, end_date)
        tenant_id = self.principal.tenant_id
        users = self._query(User).filter(User.tenant_id == tenant_id, User.is_active.is_(True)).all()
        user_stats = []
        for u in users:
            interaction_count = self._query(func.count(Interaction.id)).filter(
                Interaction.tenant_id == tenant_id,
                or_(
                    Interaction.client_id.in_(self._query(Client.id).filter(Client.assigned_to == u.id)),
                    Interaction.lead_id.in_(self._query(Lead.id).filter(Lead.assigned_to == u.id)),
                ),
                *selected.wall(Interaction.contact_date),
            ).scalar()
            leads_assigned = self._query(func.count(Lead.id)).filter(
                Lead.assigned_to == u.id, Lead.deleted_at.is_(None)).scalar()
            clients_assigned = self._query(func.count(Client.id)).filter(
                Client.assigned_to == u.id, Client.deleted_at.is_(None)).scalar()
            activity_count = self._query(func.count(ActivityLog.id)).filter(
                ActivityLog.user_id == u.id, ActivityLog.change_field.is_(None),
                *selected.instant(ActivityLog.timestamp)).scalar()
            user_stats.append({
                "user_id": u.id,
                "email": u.email,
                "interactions": interaction_count,
                "leads_assigned": leads_assigned,
                "clients_assigned": clients_assigned,
                "activity_count": activity_count,
            })
        return {"users": user_stats, "range": selected.describe()}

    def follow_up_report(self, days_threshold=30):
        """Current: overdue follow-ups (due before today) and quiet clients and leads."""
        self._bounded_integer(days_threshold, "days", lower=0)
        today, today_start = self._today()
        overdue = self._query(
            Interaction.id, Interaction.client_id, Interaction.lead_id,
            Interaction.follow_up, Interaction.summary,
            Client.name.label("client_name"), Lead.name.label("lead_name"),
        ).outerjoin(Client, Interaction.client_id == Client.id).outerjoin(
            Lead, Interaction.lead_id == Lead.id
        ).filter(
            Interaction.follow_up.isnot(None),
            Interaction.follow_up < today_start,
            Interaction.followup_status.in_(["pending", "rescheduled"]),
            self._live_interaction(),
        ).order_by(Interaction.follow_up.asc()).all()
        quiet_since = today_start - timedelta(days=days_threshold)
        recent_clients = self._query(distinct(Interaction.client_id)).filter(
            Interaction.client_id.isnot(None), Interaction.contact_date >= quiet_since)
        inactive_clients = self._query(
            Client.id, Client.name, func.max(Interaction.contact_date).label("last_interaction"),
        ).outerjoin(Interaction, Client.id == Interaction.client_id).filter(
            Client.deleted_at.is_(None), ~Client.id.in_(recent_clients),
        ).group_by(Client.id, Client.name).all()
        recent_leads = self._query(distinct(Interaction.lead_id)).filter(
            Interaction.lead_id.isnot(None), Interaction.contact_date >= quiet_since)
        inactive_leads = self._query(
            Lead.id, Lead.name, func.max(Interaction.contact_date).label("last_interaction"),
        ).outerjoin(Interaction, Lead.id == Interaction.lead_id).filter(
            Lead.deleted_at.is_(None),
            _status(Lead.lead_status).in_(OPEN_LEAD_STATUSES),
            ~Lead.id.in_(recent_leads),
        ).group_by(Lead.id, Lead.name).all()

        def days_since(value):
            return (today - value.date()).days if value else None

        return {
            "overdue_follow_ups": [{
                "interaction_id": row.id,
                "client_id": row.client_id,
                "lead_id": row.lead_id,
                "entity_name": row.client_name or row.lead_name,
                "follow_up_date": row.follow_up.isoformat(),
                "summary": row.summary,
                "days_overdue": days_since(row.follow_up),
            } for row in overdue],
            "inactive_clients": [{
                "client_id": row.id,
                "name": row.name,
                "last_interaction": row.last_interaction.isoformat() if row.last_interaction else None,
                "days_inactive": days_since(row.last_interaction),
            } for row in inactive_clients],
            "inactive_leads": [{
                "lead_id": row.id,
                "name": row.name,
                "last_interaction": row.last_interaction.isoformat() if row.last_interaction else None,
                "days_inactive": days_since(row.last_interaction),
            } for row in inactive_leads],
            "scope": "current",
            "as_of": today.isoformat(),
            "timezone": self.zone.key,
        }

    def client_retention_report(self, start_date=None, end_date=None):
        selected = self._range(start_date, end_date)
        created = selected.instant(Client.created_at)
        status_breakdown = self._query(
            Client.status, func.count(Client.id).label("count")
        ).filter(*created, Client.deleted_at.is_(None)).group_by(Client.status).all()
        churned_count = self._query(func.count(Client.id)).filter(
            Client.deleted_at.isnot(None), *selected.instant(Client.deleted_at)).scalar()
        total_active = self._query(func.count(Client.id)).filter(*created, Client.deleted_at.is_(None)).scalar()
        thirty_days_ago = local_now(self.zone) - timedelta(days=30)
        active_with_interactions = self._query(func.count(distinct(Interaction.client_id))).filter(
            Interaction.client_id.isnot(None),
            Interaction.contact_date >= thirty_days_ago,
            Interaction.client.has(Client.deleted_at.is_(None)),
        ).scalar()
        return {
            "status_breakdown": [{"status": row.status, "count": row.count} for row in status_breakdown],
            "total_active": total_active,
            "churned": churned_count,
            "active_with_recent_interactions": active_with_interactions,
            "retention_rate": round((total_active / (total_active + churned_count) * 100), 2) if (total_active + churned_count) > 0 else 0,
            "range": selected.describe(),
        }

    def project_performance_report(self, start_date=None, end_date=None):
        selected = self._range(start_date, end_date)
        filters = [Project.deleted_at.is_(None), *selected.instant(Project.created_at)]
        won = _status(Project.project_status).in_(WON_PROJECT_STATUSES)
        rows = self._query(Project.project_status, Project.value_type, Project.project_worth).filter(*filters).all()
        breakdown = {}
        for row in rows:
            status = _project_status_key(row.project_status)
            entry = breakdown.setdefault(status, {"status": status, "count": 0, "total_value": 0.0})
            entry["count"] += 1
            entry["total_value"] += _annualize(row.project_worth, row.value_type)
        total_projects = len(rows)
        won_projects = breakdown.get("completed", {}).get("count", 0)
        win_rate = round((won_projects / total_projects * 100), 2) if total_projects > 0 else 0
        if self.session.get_bind().dialect.name == "postgresql":
            duration = func.extract("epoch", Project.project_end - Project.project_start) / 86400
        else:
            duration = func.julianday(Project.project_end) - func.julianday(Project.project_start)
        avg_duration = self._query(func.avg(duration)).filter(
            *filters, Project.project_start.isnot(None), Project.project_end.isnot(None), won).scalar()
        valued = [_annualize(row.project_worth, row.value_type) for row in rows if row.project_worth is not None]
        return {
            "status_breakdown": [dict(entry, total_value=round(entry["total_value"], 2))
                                 for entry in sorted(breakdown.values(), key=lambda e: e["status"])],
            "total_projects": total_projects,
            "win_rate": win_rate,
            "avg_duration_days": round(float(avg_duration), 1) if avg_duration is not None else None,
            "avg_project_value": round(sum(valued) / len(valued), 2) if valued else None,
            "value_basis": "annualized",
            "range": selected.describe(),
        }

    def upcoming_tasks_report(self, days_ahead=30, user_filter=None):
        """Current: follow-ups due from today through today + days_ahead."""
        user_filter = self._user_filter(user_filter)
        self._bounded_integer(days_ahead, "days", lower=0)
        today, today_start = self._today()
        filters = [
            Interaction.follow_up.isnot(None),
            Interaction.follow_up >= today_start,
            Interaction.follow_up < today_start + timedelta(days=days_ahead + 1),
            Interaction.followup_status.in_(["pending", "rescheduled"]),
            self._live_interaction(),
        ]
        if user_filter is not None:
            filters.append(or_(
                Interaction.client_id.in_(self._query(Client.id).filter(Client.assigned_to == user_filter)),
                Interaction.lead_id.in_(self._query(Lead.id).filter(Lead.assigned_to == user_filter)),
            ))
        upcoming = self._query(
            Interaction.id, Interaction.client_id, Interaction.lead_id,
            Interaction.follow_up, Interaction.summary, Interaction.followup_status,
            Client.name.label("client_name"), Lead.name.label("lead_name"),
            Client.assigned_to.label("client_assigned_to"), Lead.assigned_to.label("lead_assigned_to"),
        ).outerjoin(Client, Interaction.client_id == Client.id).outerjoin(
            Lead, Interaction.lead_id == Lead.id
        ).filter(*filters).order_by(Interaction.follow_up.asc()).all()
        assigned_user_ids = {row.client_assigned_to or row.lead_assigned_to for row in upcoming} - {None}
        user_map = {}
        if assigned_user_ids:
            user_map = {u.id: u.email for u in self._query(User.id, User.email).filter(User.id.in_(assigned_user_ids)).all()}
        return {
            "upcoming_tasks": [{
                "interaction_id": row.id,
                "client_id": row.client_id,
                "lead_id": row.lead_id,
                "entity_name": row.client_name or row.lead_name,
                "follow_up_date": row.follow_up.isoformat(),
                "summary": row.summary,
                "status": row.followup_status.value if row.followup_status else None,
                "days_until": (row.follow_up.date() - today).days,
                "assigned_to": user_map.get(row.client_assigned_to or row.lead_assigned_to),
            } for row in upcoming],
            "scope": "current",
            "as_of": today.isoformat(),
            "timezone": self.zone.key,
        }

    def revenue_forecast_report(self):
        """Current: every live project with a value, annualized and weighted by status.
        The forecast is a snapshot and does not use the date range."""
        projects = self._query(
            Project.project_status, Project.project_worth, Project.value_type
        ).filter(self._live_project(), Project.project_worth.isnot(None)).all()
        forecast_by_status = {}
        total_forecast = 0.0
        total_mrr = 0.0
        total_arr = 0.0
        for project in projects:
            status = _project_status_key(project.project_status)
            worth = float(project.project_worth or 0)
            value_type = (project.value_type or "one_time").lower()
            weight = FORECAST_WEIGHTS.get(status, 0.0)
            annualized = _annualize(worth, value_type)
            weighted_value = annualized * weight
            entry = forecast_by_status.setdefault(status, {
                "count": 0, "total_value": 0.0, "annualized_value": 0.0,
                "weighted_value": 0.0, "weight": weight, "by_type": {},
            })
            entry["count"] += 1
            entry["total_value"] += worth
            entry["annualized_value"] += annualized
            entry["weighted_value"] += weighted_value
            by_type = entry["by_type"].setdefault(value_type, {"count": 0, "total_value": 0.0, "annualized_value": 0.0})
            by_type["count"] += 1
            by_type["total_value"] += worth
            by_type["annualized_value"] += annualized
            total_forecast += weighted_value
            # MRR/ARR only from won projects
            if status == "completed":
                if value_type == "monthly":
                    total_mrr += worth
                    total_arr += worth * 12
                elif value_type == "yearly":
                    total_mrr += worth / 12
                    total_arr += worth
        lead_status = _status(Lead.lead_status)
        lead_forecast = self._query(lead_status.label("status"), func.count(Lead.id).label("count")).filter(
            Lead.deleted_at.is_(None)).group_by(lead_status).all()
        return {
            "projects": [{
                "status": status,
                "count": data["count"],
                "total_value": round(data["total_value"], 2),
                "annualized_value": round(data["annualized_value"], 2),
                "weighted_value": round(data["weighted_value"], 2),
                "weight": data["weight"],
                "by_type": {
                    vt: {
                        "count": vdata["count"],
                        "total_value": round(vdata["total_value"], 2),
                        "annualized_value": round(vdata["annualized_value"], 2),
                    }
                    for vt, vdata in data["by_type"].items()
                },
            } for status, data in sorted(forecast_by_status.items())],
            "total_weighted_forecast": round(total_forecast, 2),
            "mrr_from_projects": round(total_mrr, 2),
            "arr_from_projects": round(total_arr, 2),
            "lead_pipeline": [{"status": row.status or "unknown", "count": row.count} for row in lead_forecast],
            "weights": dict(FORECAST_WEIGHTS),
            "scope": "current",
        }

    def subscription_income_report(self, start_date=None, end_date=None):
        """MRR and ARR on one day (10-A): the range's end day, or today when there
        is no end or it is in the future. A subscription counts when it had
        started by that day and was active then: active now, or cancelled after
        that day. Paused subscriptions don't count. Live clients only. With a
        range, subscriptions that started in it are reported separately,
        including those of clients trashed since."""
        selected = self._range(start_date, end_date)
        today, _ = self._today()
        as_of = min(selected.end, today) if selected.end else today
        snapshot = report_range(as_of.isoformat(), as_of.isoformat(), self.zone)
        subs = self._query(Subscription).filter(
            self._live_subscription(),
            Subscription.start_date < snapshot.local_end,
            or_(Subscription.status == "active",
                and_(Subscription.status == "cancelled", Subscription.cancelled_at.isnot(None),
                     Subscription.cancelled_at >= snapshot.utc_end)),
        ).all()
        monthly = [s for s in subs if s.billing_cycle == "monthly"]
        yearly = [s for s in subs if s.billing_cycle == "yearly"]
        monthly_revenue = sum(s.price for s in monthly)
        yearly_revenue = sum(s.price for s in yearly)
        mrr = monthly_revenue + (yearly_revenue / 12)
        arr = (monthly_revenue * 12) + yearly_revenue
        client_map: dict = {}
        for s in subs:
            entry = client_map.setdefault(s.client_id, {
                "client_id": s.client_id,
                "client_name": s.client.name if s.client else None,
                "subscription_count": 0,
                "monthly_total": 0.0,
                "yearly_total": 0.0,
                "mrr": 0.0,
            })
            entry["subscription_count"] += 1
            if s.billing_cycle == "monthly":
                entry["monthly_total"] += s.price
                entry["mrr"] += s.price
            elif s.billing_cycle == "yearly":
                entry["yearly_total"] += s.price
                entry["mrr"] += s.price / 12
        clients_list = sorted(client_map.values(), key=lambda x: x["mrr"], reverse=True)
        for entry in clients_list:
            for key in ("monthly_total", "yearly_total", "mrr"):
                entry[key] = round(entry[key], 2)
        new_in_period = None
        if selected.start or selected.end:
            new_subs = self._query(Subscription).filter(*selected.wall(Subscription.start_date)).all()
            new_mrr = sum(s.price if s.billing_cycle == "monthly" else s.price / 12
                          for s in new_subs if s.billing_cycle in ("monthly", "yearly"))
            new_in_period = {"count": len(new_subs), "mrr": round(new_mrr, 2)}
        return {
            "active_subscriptions": len(subs),
            "mrr": round(mrr, 2),
            "arr": round(arr, 2),
            "monthly_subscription_count": len(monthly),
            "yearly_subscription_count": len(yearly),
            "monthly_revenue": round(monthly_revenue, 2),
            "yearly_revenue": round(yearly_revenue, 2),
            "by_client": clients_list,
            "new_in_period": new_in_period,
            "scope": "as_of",
            "as_of": as_of.isoformat(),
            "range": selected.describe(),
        }

    def upcoming_renewals_report(self, days_ahead=60, cycle_filter=None):
        """Current: renewals from today through today + days_ahead, every billing
        cycle unless one is chosen. Renewal dates are calendar dates."""
        self._bounded_integer(days_ahead, "days", lower=0)
        if cycle_filter not in RENEWAL_CYCLES:
            raise ValueError("Invalid billing cycle")
        today, today_start = self._today()
        subs = self._query(Subscription).filter(
            Subscription.status == "active",
            self._live_subscription(),
            Subscription.billing_cycle.in_(RENEWAL_CYCLES[cycle_filter]),
            Subscription.renewal_date.isnot(None),
            Subscription.renewal_date >= today_start,
            Subscription.renewal_date < today_start + timedelta(days=days_ahead + 1),
        ).order_by(Subscription.renewal_date.asc(), Subscription.id.asc()).all()
        return {
            "days_ahead": days_ahead,
            "upcoming_renewals": [
                {
                    "subscription_id": s.id,
                    "client_id": s.client_id,
                    "client_name": s.client.name if s.client else None,
                    "plan_name": s.plan_name,
                    "price": s.price,
                    "billing_cycle": s.billing_cycle,
                    "renewal_date": s.renewal_date.date().isoformat(),
                    "days_until_renewal": (s.renewal_date.date() - today).days,
                }
                for s in subs
            ],
            "total": len(subs),
            "scope": "current",
            "as_of": today.isoformat(),
            "timezone": self.zone.key,
        }

    def converted_leads_report(self, start_date=None, end_date=None):
        """Leads converted to a client in the period (by conversion date)."""
        selected = self._range(start_date, end_date)
        conversion_date = self._conversion_date()
        leads = self._query(
            Lead.id, Lead.name, Lead.lead_source, Lead.created_at,
            conversion_date.label("converted_on"), Lead.assigned_to,
        ).filter(self._converted(), *selected.instant(conversion_date)).order_by(
            conversion_date.desc().nullslast(), Lead.id.desc()).all()
        lead_ids = [lead.id for lead in leads]
        client_map = {}
        if lead_ids:
            clients = self._query(Client.source_lead_id, Client.id, Client.name, Client.deleted_at).filter(
                Client.source_lead_id.in_(lead_ids)).order_by(Client.deleted_at.isnot(None), Client.id).all()
            for client in clients:
                # Prefer the live client when a lead has more than one.
                client_map.setdefault(client.source_lead_id, {"id": client.id, "name": client.name})
        user_ids = {lead.assigned_to for lead in leads if lead.assigned_to}
        user_map = {}
        if user_ids:
            user_map = {u.id: u.email for u in self._query(User.id, User.email).filter(User.id.in_(user_ids)).all()}
        results = []
        for lead in leads:
            client = client_map.get(lead.id)
            results.append({
                "lead_id": lead.id,
                "name": lead.name,
                "lead_source": lead.lead_source,
                "converted_on": lead.converted_on.isoformat() + "Z" if lead.converted_on else None,
                "days_in_pipeline": (lead.converted_on - lead.created_at).days
                if lead.created_at and lead.converted_on else None,
                "client_id": client["id"] if client else None,
                "client_name": client["name"] if client else None,
                "assigned_to": user_map.get(lead.assigned_to),
            })
        return {
            "converted_leads": results,
            "total": len(results),
            "range": selected.describe(),
        }
