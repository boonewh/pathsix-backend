"""R-1 report correctness: one shared definition of ranges, won, money and live records.

Synthetic data only. Each test names the review finding it covers (10-A .. 10-J, 04-E).
"""
import json
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from test_security_boundaries import crm
from app.models import Client, Interaction, Lead, Project, Subscription, User
from app.services.principal import Principal
from app.services.reports import ReportService
from app.utils.report_range import report_range
from app.utils.sales_activity_report import build_report

ADMIN = Principal(1, 1, frozenset({"admin"}))
CHICAGO = "America/Chicago"


def service(db, zone=None):
    return ReportService(db, ADMIN, zone)


def utc_naive(aware):
    return aware.astimezone(timezone.utc).replace(tzinfo=None)


def today_start(zone=CHICAGO):
    return datetime.now(ZoneInfo(zone)).replace(tzinfo=None, hour=0, minute=0, second=0, microsecond=0)


@pytest.fixture
def clean(crm):
    """The crm fixture minus its default lead, project and interactions for tenant 1."""
    call, factory, app = crm
    with factory() as db:
        db.query(Interaction).filter(Interaction.tenant_id == 1).delete()
        db.query(Project).filter(Project.tenant_id == 1).delete()
        db.query(Lead).filter(Lead.tenant_id == 1).delete()
        db.add(User(id=4, tenant_id=1, email="rep@example.test", password_hash="unused"))
        db.commit()
    return call, factory


# ---- the range contract (10-B, 10-J) ------------------------------------------

def test_range_is_whole_local_days_with_the_end_day_included():
    selected = report_range("2026-06-01", "2026-06-30", ZoneInfo(CHICAGO))
    assert selected.local_start == datetime(2026, 6, 1)
    assert selected.local_end == datetime(2026, 7, 1)
    assert selected.utc_start == datetime(2026, 6, 1, 5)  # CDT is UTC-5
    assert selected.utc_end == datetime(2026, 7, 1, 5)
    assert report_range("2026-06-01T00:00:00Z", "2026-06-01T00:00:00Z").end.isoformat() == "2026-06-01"
    for bad in (("2026-06-02", "2026-06-01"), ("bad", None), ("2026-6-1", None), (None, "2026-02-30")):
        with pytest.raises(ValueError):
            report_range(*bad)


def test_end_day_and_time_zone_are_respected_by_period_reports(clean):
    call, factory = clean
    with factory() as db:
        # 03:00 UTC on June 1 is still May 31 in Chicago.
        db.add(Lead(id=10, tenant_id=1, created_by=1, name="Late May lead",
                    created_at=utc_naive(datetime(2026, 6, 1, 3, tzinfo=timezone.utc))))
        # 02:00 UTC on July 1 is the evening of June 30 in Chicago.
        db.add(Lead(id=11, tenant_id=1, created_by=1, name="Last day lead",
                    created_at=datetime(2026, 7, 1, 2, 0)))
        db.commit()
    with factory() as db:
        assert service(db).conversion_rate_report("2026-06-01", "2026-06-30")["overall"]["total_leads"] == 1
        assert service(db).conversion_rate_report("2026-06-01", "2026-07-01")["overall"]["total_leads"] == 2
        chicago = service(db, CHICAGO)
        assert chicago.conversion_rate_report("2026-05-31", "2026-05-31")["overall"]["total_leads"] == 1
        assert chicago.conversion_rate_report("2026-06-01", "2026-06-30")["overall"]["total_leads"] == 1
        assert chicago.conversion_rate_report("2026-06-30", "2026-06-30")["overall"]["total_leads"] == 1
        assert chicago.conversion_rate_report("2026-07-01", "2026-07-01")["overall"]["total_leads"] == 0
        assert chicago.get_reports("2026-05-31", "2026-07-01")["range"] == {
            "start_date": "2026-05-31", "end_date": "2026-07-01", "timezone": CHICAGO}
    status, raw = call("GET", "/api/reports/conversion-rate?start_date=2026-05-31&end_date=2026-05-31&tz=" + CHICAGO)
    assert status == 200 and json.loads(raw)["overall"]["total_leads"] == 1
    for bad in ("Not/AZone", "x" * 65):
        assert call("GET", "/api/reports/pipeline?tz=" + bad)[0] == 400
    assert call("POST", "/api/reports/summary", {"tz": "Not/AZone"})[0] == 400


def test_sales_activity_includes_the_end_day_in_the_viewer_zone(clean):
    _, factory = clean
    with factory() as db:
        db.add(Lead(id=10, tenant_id=1, created_by=1, name="Evening lead",
                    created_at=utc_naive(datetime(2026, 6, 1, 3, tzinfo=timezone.utc))))
        db.commit()
        assert build_report(db, 1, "2026-05-31", "2026-05-31", zone=ZoneInfo(CHICAGO))["total"] == 1
        assert build_report(db, 1, "2026-05-31", "2026-05-31")["total"] == 0
        assert build_report(db, 1, "2026-06-01", "2026-06-01")["total"] == 1
        assert service(db, CHICAGO).sales_activity_report("2026-05-31", "2026-05-31")["timezone"] == CHICAGO


# ---- won and converted (04-E, 10-H) ---------------------------------------------

def test_a_lead_is_converted_only_when_a_client_was_made_from_it(clean):
    _, factory = clean
    now = datetime.utcnow()
    with factory() as db:
        db.add_all([
            Lead(id=10, tenant_id=1, created_by=1, assigned_to=1, name="Status only", lead_status="won"),
            Lead(id=11, tenant_id=1, created_by=1, assigned_to=1, name="Capital W", lead_status="Won",
                 converted_on=now, deleted_at=now),
            Lead(id=12, tenant_id=1, created_by=1, name="Trashed manual win", lead_status="won", deleted_at=now),
            Lead(id=13, tenant_id=1, created_by=1, assigned_to=1, name="Open", lead_status="open"),
            Lead(id=14, tenant_id=1, created_by=1, assigned_to=1, name="No date", lead_status="won", deleted_at=now,
                 created_at=now - timedelta(days=4)),
        ])
        db.flush()
        db.query(Client).filter(Client.id == 1).update({"source_lead_id": 11})
        db.add(Client(id=10, tenant_id=1, created_by=1, name="From lead 14", source_lead_id=14,
                      created_at=now - timedelta(hours=1)))
        db.commit()
    with factory() as db:
        reports = service(db)
        overall = reports.conversion_rate_report()["overall"]
        # Leads 10, 11, 13, 14 count; the trashed manual win (12) does not.
        assert (overall["total_leads"], overall["converted_leads"], overall["conversion_rate"]) == (4, 2, 50.0)
        assert overall["avg_days_to_convert"] == 2.0  # lead 11: about 0 days, lead 14: about 4 days
        assert reports.get_reports()["converted_leads"] == 2
        assert sum(s["converted"] for s in reports.lead_source_report()["sources"]) == 2
        converted = reports.converted_leads_report()
        assert [row["lead_id"] for row in converted["converted_leads"]] == [11, 14]
        assert converted["converted_leads"][1]["client_id"] == 10
        statuses = {row["status"]: row["count"] for row in reports.sales_pipeline()["leads"]}
        assert statuses == {"won": 3, "open": 1}


def test_won_projects_accept_completed_and_won(clean):
    _, factory = clean
    with factory() as db:
        for pid, status in ((10, "completed"), (11, "Won"), (12, "lost"), (13, "active")):
            db.add(Project(id=pid, tenant_id=1, created_by=1, client_id=1, project_name=f"P{pid}",
                           project_status=status, project_worth=100, value_type="one_time"))
        db.commit()
        summary = service(db).get_reports()
        assert (summary["won_projects"], summary["lost_projects"], summary["total_won_value"]) == (2, 1, 200)
        performance = service(db).project_performance_report()
        assert performance["win_rate"] == 50.0
        assert {e["status"]: e["count"] for e in performance["status_breakdown"]} == {"completed": 2, "lost": 1, "active": 1}


# ---- money (10-E, 10-F, 10-I) ----------------------------------------------------

def test_forecast_weights_and_annualized_totals(clean):
    _, factory = clean
    with factory() as db:
        db.add(Client(id=10, tenant_id=1, created_by=1, name="Trashed client", deleted_at=datetime.utcnow()))
        rows = ((10, 1, "active", 1000, "one_time"), (11, 1, "pending", 5000, "one_time"),
                (12, 1, "completed", 100, "monthly"), (13, 1, "cancelled", 9000, "one_time"),
                (14, 1, "lost", 7000, "yearly"), (15, 10, "completed", 999, "one_time"))
        for pid, client, status, worth, value_type in rows:
            db.add(Project(id=pid, tenant_id=1, created_by=1, client_id=client, project_name=f"P{pid}",
                           project_status=status, project_worth=worth, value_type=value_type))
        db.commit()
    with factory() as db:
        forecast = service(db).revenue_forecast_report()
        by_status = {row["status"]: row for row in forecast["projects"]}
        assert forecast["weights"]["active"] == 0.3 and forecast["weights"]["pending"] == 0
        assert by_status["active"]["weighted_value"] == 300
        assert by_status["pending"]["weighted_value"] == 0 and by_status["cancelled"]["weighted_value"] == 0
        assert by_status["completed"]["count"] == 1  # the trashed client's project is not current
        assert forecast["total_weighted_forecast"] == 300 + 1200
        assert forecast["mrr_from_projects"] == 100 and forecast["scope"] == "current"
        pipeline = {row["status"]: row for row in service(db).sales_pipeline()["projects"]}
        assert pipeline["completed"]["annualized_value"] == 1200 + 999
        assert pipeline["completed"]["total_value"] == 100 + 999
        assert pipeline["lost"]["annualized_value"] == 7000


def test_top_clients_rank_by_won_plus_active_and_skip_trashed_clients(clean):
    _, factory = clean
    with factory() as db:
        db.add_all([Client(id=10, tenant_id=1, created_by=1, name="Big loser"),
                    Client(id=11, tenant_id=1, created_by=1, name="Real winner"),
                    Client(id=12, tenant_id=1, created_by=1, name="Trashed", deleted_at=datetime.utcnow())])
        rows = ((10, 10, "lost", 50000, "one_time"), (11, 11, "completed", 100, "monthly"),
                (12, 11, "active", 500, "one_time"), (13, 12, "completed", 90000, "one_time"),
                (14, 11, "pending", 40, "monthly"))
        for pid, client, status, worth, value_type in rows:
            db.add(Project(id=pid, tenant_id=1, created_by=1, client_id=client, project_name=f"P{pid}",
                           project_status=status, project_worth=worth, value_type=value_type))
        db.commit()
        clients = service(db).revenue_by_client()["clients"]
        assert [c["client_name"] for c in clients] == ["Real winner", "Big loser"]
        winner = clients[0]
        assert (winner["won_value"], winner["active_value"], winner["pending_value"]) == (1200, 500, 480)
        assert winner["total_value"] == 1200 + 500 + 480 and winner["mrr"] == 100


# ---- subscriptions (10-A, 10-C, 10-G) ------------------------------------------

def test_mrr_is_current_and_new_in_period_is_separate(clean):
    _, factory = clean
    with factory() as db:
        db.add(Client(id=10, tenant_id=1, created_by=1, name="Trashed", deleted_at=datetime.utcnow()))
        db.add_all([
            Subscription(tenant_id=1, client_id=1, created_by=1, plan_name="Old monthly", price=200,
                         billing_cycle="monthly", status="active", start_date=datetime(2025, 1, 15)),
            Subscription(tenant_id=1, client_id=1, created_by=1, plan_name="June yearly", price=600,
                         billing_cycle="yearly", status="active", start_date=datetime(2026, 6, 30)),
            Subscription(tenant_id=1, client_id=1, created_by=1, plan_name="Cancelled", price=999,
                         billing_cycle="monthly", status="cancelled", start_date=datetime(2025, 1, 1)),
            Subscription(tenant_id=1, client_id=10, created_by=1, plan_name="Trashed client", price=888,
                         billing_cycle="monthly", status="active", start_date=datetime(2025, 1, 1)),
        ])
        db.commit()
        june = service(db).subscription_income_report("2026-06-01", "2026-06-30")
        assert (june["mrr"], june["arr"], june["active_subscriptions"]) == (250, 3000, 2)
        assert june["new_in_period"] == {"count": 1, "mrr": 50}
        assert service(db).subscription_income_report()["new_in_period"] is None


def test_renewals_cover_every_cycle_by_calendar_day(clean):
    call, factory = clean
    start = today_start("UTC")
    with factory() as db:
        db.add(Client(id=10, tenant_id=1, created_by=1, name="Trashed", deleted_at=datetime.utcnow()))
        for name, cycle, renewal, client in (("Today monthly", "monthly", start, 1),
                                             ("Ten days yearly", "yearly", start + timedelta(days=10), 1),
                                             ("Last day", "monthly", start + timedelta(days=60, hours=23), 1),
                                             ("Too late", "monthly", start + timedelta(days=61), 1),
                                             ("Yesterday", "monthly", start - timedelta(days=1), 1),
                                             ("Trashed client", "monthly", start + timedelta(days=2), 10)):
            db.add(Subscription(tenant_id=1, client_id=client, created_by=1, plan_name=name, price=10,
                                billing_cycle=cycle, status="active", start_date=datetime(2025, 1, 1),
                                renewal_date=renewal))
        db.commit()
        renewals = service(db).upcoming_renewals_report()
        assert [r["plan_name"] for r in renewals["upcoming_renewals"]] == ["Today monthly", "Ten days yearly", "Last day"]
        assert renewals["upcoming_renewals"][0]["days_until_renewal"] == 0
        assert renewals["upcoming_renewals"][0]["renewal_date"] == start.date().isoformat()
        assert renewals["upcoming_renewals"][2]["days_until_renewal"] == 60
        assert [r["plan_name"] for r in service(db).upcoming_renewals_report(cycle_filter="yearly")["upcoming_renewals"]] == ["Ten days yearly"]
        with pytest.raises(ValueError):
            service(db).upcoming_renewals_report(cycle_filter="weekly")
    assert call("GET", "/api/reports/subscriptions/upcoming-renewals?cycle=weekly")[0] == 400


# ---- follow-ups by calendar day, live parents (10-G, 10-J) ------------------------

def test_overdue_and_upcoming_use_the_viewer_calendar_day_and_live_parents(clean):
    _, factory = clean
    start = today_start(CHICAGO)
    with factory() as db:
        db.add_all([Lead(id=10, tenant_id=1, created_by=1, name="Live lead", lead_status="open"),
                    Lead(id=11, tenant_id=1, created_by=1, name="Trashed lead", lead_status="open",
                         deleted_at=datetime.utcnow())])
        db.flush()
        for summary, lead, follow_up in (("Earlier today", 10, start + timedelta(minutes=1)),
                                         ("Yesterday", 10, start - timedelta(minutes=1)),
                                         ("Trashed yesterday", 11, start - timedelta(minutes=1)),
                                         ("Last upcoming day", 10, start + timedelta(days=7, hours=23)),
                                         ("Past the window", 10, start + timedelta(days=8))):
            db.add(Interaction(tenant_id=1, lead_id=lead, summary=summary, contact_date=start - timedelta(days=90),
                               follow_up=follow_up))
        db.commit()
        reports = service(db, CHICAGO)
        overdue = reports.follow_up_report()["overdue_follow_ups"]
        assert [(o["summary"], o["days_overdue"]) for o in overdue] == [("Yesterday", 1)]
        upcoming = reports.upcoming_tasks_report(days_ahead=7)["upcoming_tasks"]
        assert [(u["summary"], u["days_until"]) for u in upcoming] == [("Earlier today", 0), ("Last upcoming day", 7)]
        inactive = reports.follow_up_report(days_threshold=30)["inactive_leads"]
        assert [(i["name"], i["days_inactive"]) for i in inactive] == [("Live lead", 90)]


# ---- rep filter covers projects ----------------------------------------------------

def test_pipeline_rep_filter_covers_leads_and_the_reps_projects(clean):
    _, factory = clean
    with factory() as db:
        db.add_all([Lead(id=10, tenant_id=1, created_by=1, assigned_to=4, name="Rep lead", lead_status="open"),
                    Lead(id=11, tenant_id=1, created_by=1, assigned_to=1, name="Admin lead", lead_status="open"),
                    Client(id=10, tenant_id=1, created_by=1, assigned_to=4, name="Rep client")])
        db.flush()
        db.add_all([
            Project(id=10, tenant_id=1, created_by=1, assigned_to=4, client_id=1, project_name="Assigned to rep",
                    project_status="active", project_worth=10),
            Project(id=11, tenant_id=1, created_by=1, client_id=10, project_name="On rep's client",
                    project_status="active", project_worth=20),
            Project(id=12, tenant_id=1, created_by=1, assigned_to=1, client_id=10, project_name="Reassigned away",
                    project_status="active", project_worth=40),
        ])
        db.commit()
        pipeline = service(db).sales_pipeline(user_filter=4)
        assert pipeline["leads"] == [{"status": "open", "count": 1}]
        assert pipeline["projects"][0]["count"] == 2 and pipeline["projects"][0]["total_value"] == 30
        foreign = service(db).sales_pipeline(user_filter=2)  # a user in another company
        assert foreign["leads"] == [] and foreign["projects"] == []


# ---- round 2: Codex review findings ------------------------------------------------

def test_conversion_is_dated_by_the_client_not_the_won_stage(clean):
    _, factory = clean
    with factory() as db:
        db.add_all([
            Lead(id=10, tenant_id=1, created_by=1, name="Won in May, converted in June", lead_status="won",
                 created_at=datetime(2026, 4, 1), converted_on=datetime(2026, 5, 20)),
            Lead(id=11, tenant_id=1, created_by=1, name="Foreign client points here", lead_status="open",
                 created_at=datetime(2026, 4, 1)),
        ])
        db.flush()
        db.add(Client(id=10, tenant_id=1, created_by=1, name="June client", source_lead_id=10,
                      converted_on=datetime(2026, 6, 10), created_at=datetime(2026, 6, 10)))
        db.add(Client(id=11, tenant_id=2, created_by=2, name="FOREIGN client", source_lead_id=11))
        db.commit()
        reports = service(db)
        june = reports.converted_leads_report("2026-06-01", "2026-06-30")["converted_leads"]
        assert [r["lead_id"] for r in june] == [10]
        assert reports.converted_leads_report("2026-05-01", "2026-05-31")["total"] == 0
        assert reports.converted_leads_report()["converted_leads"][0]["days_in_pipeline"] == 70
        overall = reports.conversion_rate_report()["overall"]
        # The other company's client does not convert lead 11.
        assert (overall["total_leads"], overall["converted_leads"]) == (2, 1)
        assert "FOREIGN" not in json.dumps(reports.converted_leads_report())


def test_mrr_is_a_snapshot_on_the_range_end_day(clean):
    _, factory = clean
    future = datetime.utcnow() + timedelta(days=30)
    with factory() as db:
        db.add(Client(id=10, tenant_id=1, created_by=1, name="Trashed", deleted_at=datetime.utcnow()))
        rows = (
            ("Running", 100, "active", datetime(2026, 1, 1), None, 1),
            ("Cancelled in July", 30, "cancelled", datetime(2026, 1, 1), datetime(2026, 7, 15), 1),
            ("Starts in August", 7, "active", datetime(2026, 8, 1), None, 1),
            ("Starts next month", 5, "active", future, None, 1),
            ("Paused", 11, "paused", datetime(2026, 1, 1), None, 1),
            ("Trashed client", 13, "active", datetime(2026, 6, 5), None, 10),
        )
        for name, price, status, start, cancelled, client in rows:
            db.add(Subscription(tenant_id=1, client_id=client, created_by=1, plan_name=name, price=price,
                                billing_cycle="monthly", status=status, start_date=start, cancelled_at=cancelled))
        db.commit()
        june = service(db).subscription_income_report("2026-06-01", "2026-06-30")
        assert june["as_of"] == "2026-06-30"
        assert june["mrr"] == 130  # running, plus the one cancelled after June
        assert june["new_in_period"] == {"count": 1, "mrr": 13}  # history keeps the trashed client's start
        now = service(db).subscription_income_report()
        assert now["mrr"] == 107  # running + August start; not the future start, cancelled or paused
        assert now["as_of"] == today_start("UTC").date().isoformat()
        assert service(db).subscription_income_report(end_date="2999-01-01")["as_of"] == now["as_of"]


def test_sales_activity_compares_legacy_interactions_by_wall_clock(clean):
    _, factory = clean
    with factory() as db:
        # Logged at 00:30 on June 30 in the user's own time; no audit row exists.
        db.add(Interaction(tenant_id=1, client_id=1, summary="Early call", contact_date=datetime(2026, 6, 30, 0, 30)))
        db.commit()
        chicago = build_report(db, 1, "2026-06-30", "2026-06-30", zone=ZoneInfo(CHICAGO))
        assert chicago["total"] == 1
        assert chicago["events"][0]["occurred_at"] == "2026-06-30T00:30:00"
        assert build_report(db, 1, "2026-06-29", "2026-06-29", zone=ZoneInfo(CHICAGO))["total"] == 0


def test_rep_filter_ignores_rows_carrying_a_foreign_user_id(clean):
    _, factory = clean
    with factory() as db:
        db.add_all([
            Lead(id=10, tenant_id=1, created_by=1, assigned_to=2, name="Malformed lead", lead_status="open"),
            Project(id=10, tenant_id=1, created_by=1, assigned_to=2, client_id=1,
                    project_name="Malformed project", project_status="active", project_worth=5),
            Interaction(tenant_id=1, client_id=1, summary="Upcoming",
                        follow_up=today_start("UTC") + timedelta(days=1)),
        ])
        db.query(Client).filter(Client.id == 1).update({"assigned_to": 2})
        db.commit()
        reports = service(db)
        pipeline = reports.sales_pipeline(user_filter=2)
        assert pipeline["leads"] == [] and pipeline["projects"] == []
        assert reports.upcoming_tasks_report(user_filter=2)["upcoming_tasks"] == []
        assert len(reports.upcoming_tasks_report()["upcoming_tasks"]) == 1


def test_forecast_skips_trashed_projects_and_projects_under_a_trashed_lead(clean):
    _, factory = clean
    now = datetime.utcnow()
    with factory() as db:
        db.add(Lead(id=10, tenant_id=1, created_by=1, name="Trashed lead", deleted_at=now))
        db.flush()
        db.add_all([
            Project(id=10, tenant_id=1, created_by=1, lead_id=10, project_name="Under trashed lead",
                    project_status="active", project_worth=1000),
            Project(id=11, tenant_id=1, created_by=1, client_id=1, project_name="Trashed project",
                    project_status="active", project_worth=1000, deleted_at=now),
            Project(id=12, tenant_id=1, created_by=1, client_id=1, project_name="Live",
                    project_status="active", project_worth=100),
        ])
        db.commit()
        assert service(db).revenue_forecast_report()["total_weighted_forecast"] == 30
