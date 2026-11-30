"""R-3 My reports: a rep's own activity, pipeline and coverage.

Synthetic data only. Each section names the brief's acceptance criterion (r3-brief.md).
"""
import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from test_security_boundaries import crm
from app.models import ActivityLog, ActivityType, Client, FollowUpStatus, Interaction, Lead, Project, User

CHICAGO = "America/Chicago"
JUNE = "start_date=2026-06-01&end_date=2026-06-30"


def today_start(zone=CHICAGO):
    return datetime.now(ZoneInfo(zone)).replace(tzinfo=None, hour=0, minute=0, second=0, microsecond=0)


def local_today(zone=CHICAGO):
    return datetime.now(ZoneInfo(zone)).date()


def log(user, action, kind, entity_id, when, **change):
    return ActivityLog(tenant_id=1, user_id=user, action=action, entity_type=kind, entity_id=entity_id,
                       timestamp=when, description=f"Synthetic {kind} {entity_id}", **change)


def change(user, kind, entity_id, when, field, old, new, due_at=None):
    return log(user, ActivityType.edited, kind, entity_id, when, change_field=field, old_value=old,
               new_value=new, due_at=due_at)


def get(call, path, user=4):
    status, raw = call("GET", path, user=user)
    assert status == 200, raw
    return json.loads(raw)


@pytest.fixture
def clean(crm):
    """The crm fixture minus tenant 1's default lead, project and interaction, plus two
    ordinary reps (4 and 5) in tenant 1."""
    call, factory, app = crm
    with factory() as db:
        db.query(Interaction).filter(Interaction.tenant_id == 1).delete()
        db.query(Project).filter(Project.tenant_id == 1).delete()
        db.query(Lead).filter(Lead.tenant_id == 1).delete()
        db.add_all([User(id=4, tenant_id=1, email="rep4@example.test", password_hash="unused"),
                    User(id=5, tenant_id=1, email="rep5@example.test", password_hash="unused")])
        db.commit()
    return call, factory


# 1. a rep gets their own activity -----------------------------------------------------

@pytest.fixture
def june(clean):
    call, factory = clean
    created = ActivityType.created
    old = datetime(2026, 1, 5, 12)
    with factory() as db:
        db.add_all([
            Lead(id=10, tenant_id=1, created_by=4, assigned_to=4, name="Rep four lead",
                 created_at=datetime(2026, 6, 10, 15)),
            Lead(id=11, tenant_id=1, created_by=5, assigned_to=5, name="Rep five lead",
                 created_at=datetime(2026, 6, 10, 16)),
            Lead(id=12, tenant_id=1, created_by=4, assigned_to=4, name="Converted in July", created_at=old),
            Project(id=20, tenant_id=1, created_by=4, project_name="Won job", project_status="completed",
                    project_worth=100, value_type="monthly", created_at=old),
            Project(id=21, tenant_id=1, created_by=4, project_name="Lost job", project_status="lost",
                    project_worth=500, value_type="one_time", created_at=old),
            Project(id=22, tenant_id=1, created_by=4, project_name="Cancelled job", project_status="cancelled",
                    project_worth=300, value_type="yearly", created_at=old),
        ])
        db.flush()
        db.add_all([
            Interaction(id=10, tenant_id=1, lead_id=10, summary="Call", interaction_type="call",
                        contact_date=datetime(2026, 6, 11, 9)),
            Interaction(id=11, tenant_id=1, lead_id=10, summary="No kind", contact_date=datetime(2026, 6, 11, 11)),
            Interaction(id=12, tenant_id=1, lead_id=10, summary="Legacy", contact_date=datetime(2026, 6, 12, 10)),
            Interaction(id=13, tenant_id=1, lead_id=11, summary="Other rep", interaction_type="meeting",
                        contact_date=datetime(2026, 6, 11, 10)),
            Client(id=20, tenant_id=1, created_by=4, name="Converted synthetic", source_lead_id=10,
                   converted_on=datetime(2026, 6, 20, 12), created_at=datetime(2026, 6, 20, 12)),
            Client(id=21, tenant_id=1, created_by=5, name="Other rep conversion", source_lead_id=11,
                   converted_on=datetime(2026, 6, 21, 12), created_at=datetime(2026, 6, 21, 12)),
            Client(id=22, tenant_id=1, created_by=4, name="July conversion", source_lead_id=12,
                   converted_on=datetime(2026, 7, 2, 12), created_at=datetime(2026, 7, 2, 12)),
            # Ordinary activity rows (the event list).
            log(4, created, "lead", 10, datetime(2026, 6, 10, 15)),
            log(5, created, "lead", 11, datetime(2026, 6, 10, 16)),
            log(4, created, "interaction", 10, datetime(2026, 6, 11, 14)),
            log(4, created, "interaction", 11, datetime(2026, 6, 11, 16)),
            log(5, created, "interaction", 13, datetime(2026, 6, 11, 15)),
            # Interaction 99 was deleted since; 03:00 UTC on July 1 is June 30 in Chicago.
            log(4, created, "interaction", 99, datetime(2026, 7, 1, 3)),
            log(4, ActivityType.edited, "lead", 10, datetime(2026, 6, 12, 15)),
            # Follow-up outcomes. 03:00 UTC on June 16 is June 15 in Chicago: on time there, late in UTC.
            change(4, "interaction", 10, datetime(2026, 6, 16, 3), "followup_status", "pending", "completed",
                   datetime(2026, 6, 15, 9)),
            change(4, "interaction", 10, datetime(2026, 6, 17, 15), "followup_status", "pending", "completed",
                   datetime(2026, 6, 15, 9)),
            change(4, "interaction", 10, datetime(2026, 6, 18, 15), "followup_status", "pending", "completed"),
            change(4, "interaction", 10, datetime(2026, 6, 19, 15), "followup_status", "pending", "rescheduled",
                   datetime(2026, 6, 19, 9)),
            change(4, "interaction", 10, datetime(2026, 6, 19, 16), "follow_up", "2026-06-20T09:00:00",
                   "2026-06-22T09:00:00", datetime(2026, 6, 20, 9)),
            change(4, "interaction", 10, datetime(2026, 6, 19, 17), "follow_up", None, "2026-06-25T09:00:00"),
            change(4, "interaction", 10, datetime(2026, 6, 20, 15), "followup_status", "pending", "contacted"),
            change(5, "interaction", 13, datetime(2026, 6, 16, 15), "followup_status", "pending", "completed"),
            # Stage moves. A record's first status is not a move.
            change(4, "lead", 10, datetime(2026, 6, 10, 15), "lead_status", None, "open"),
            change(4, "lead", 10, datetime(2026, 6, 13, 15), "lead_status", "open", "qualified"),
            change(4, "lead", 10, datetime(2026, 6, 14, 15), "lead_status", "qualified", "lost"),
            change(4, "project", 20, datetime(2026, 6, 15, 15), "project_status", "active", "completed"),
            change(4, "project", 21, datetime(2026, 6, 15, 16), "project_status", "pending", "lost"),
            change(4, "project", 22, datetime(2026, 6, 15, 17), "project_status", "active", "cancelled"),
            change(5, "lead", 11, datetime(2026, 6, 14, 16), "lead_status", "open", "lost"),
        ])
        db.commit()
    return call, factory


def test_a_rep_is_credited_only_for_their_own_rows(june):
    call, _ = june
    report = get(call, f"/api/reports/my/activity?{JUNE}&tz={CHICAGO}")
    assert (report["user_id"], report["email"], report["timezone"]) == (4, "rep4@example.test", CHICAGO)
    assert report["tracked_since"] == "2026-06-10T15:00:00Z"
    assert report["counts"] == {"leads_created": 1, "clients_created": 1, "projects_created": 0,
                                "interactions": 3, "edits": 1, "deletions": 0, "views": 0, "total": 6}
    assert report["total"] == 6 and len(report["events"]) == 6
    assert {event["user_id"] for event in report["events"]} == {4}
    seen = {(event["entity_type"], event["entity_id"]) for event in report["events"]}
    # Another rep's work and the legacy (unattributed) interaction 12 never appear.
    assert not seen & {("interaction", 12), ("interaction", 13), ("lead", 11), ("client", 21)}
    assert report["interactions_by_type"] == {"call": 1, "meeting": 0, "email": 0, "text": 0, "other": 0,
                                              "not_recorded": 2}


def test_follow_ups_split_on_time_and_late_by_the_local_day(june):
    call, _ = june
    chicago = get(call, f"/api/reports/my/activity?{JUNE}&tz={CHICAGO}")["follow_ups"]
    assert chicago == {"completed_on_time": 2, "completed_late": 1, "rescheduled": 2, "contacted": 1}
    utc = get(call, f"/api/reports/my/activity?{JUNE}")["follow_ups"]
    assert utc == {"completed_on_time": 1, "completed_late": 2, "rescheduled": 2, "contacted": 1}


def test_stage_moves_and_conversions_are_counted(june):
    call, _ = june
    report = get(call, f"/api/reports/my/activity?{JUNE}&tz={CHICAGO}")
    assert report["stage_moves"] == [
        {"field": "lead_status", "from": "open", "to": "qualified", "count": 1},
        {"field": "lead_status", "from": "qualified", "to": "lost", "count": 1},
        {"field": "project_status", "from": "active", "to": "cancelled", "count": 1},
        {"field": "project_status", "from": "active", "to": "completed", "count": 1},
        {"field": "project_status", "from": "pending", "to": "lost", "count": 1},
    ]
    assert report["leads_lost"] == 1
    assert report["leads_converted"] == 1
    assert report["projects_won"] == {"count": 1, "valued_count": 1, "annualized_value": 1200.0}
    assert report["projects_lost"] == {"count": 1, "valued_count": 1, "annualized_value": 500.0}
    assert report["projects_cancelled"] == {"count": 1, "valued_count": 1, "annualized_value": 300.0}
    other = get(call, f"/api/reports/my/activity?{JUNE}&tz={CHICAGO}", user=5)
    assert other["counts"]["total"] == 3 and other["leads_lost"] == 1 and other["leads_converted"] == 1
    assert other["follow_ups"]["completed_on_time"] == 1 and other["projects_won"]["count"] == 0


def test_a_reassigned_projects_value_is_not_shown_to_its_former_owner(clean):
    call, factory = clean
    with factory() as db:
        db.add(Project(id=25, tenant_id=1, created_by=4, assigned_to=4, project_name="Handed-over win",
                       project_status="completed", project_worth=100, value_type="one_time",
                       created_at=datetime(2026, 1, 5, 12)))
        db.add(change(4, "project", 25, datetime(2026, 6, 15, 15), "project_status", "active", "completed"))
        db.commit()
    with factory() as db:
        project = db.get(Project, 25)
        project.assigned_to, project.project_worth, project.value_type = 5, 400, "monthly"
        db.commit()
    four = get(call, f"/api/reports/my/activity?{JUNE}&tz={CHICAGO}")
    assert four["projects_won"] == {"count": 1, "valued_count": 0, "annualized_value": 0}
    five = get(call, f"/api/reports/my/activity?{JUNE}&tz={CHICAGO}", user=5)
    assert five["projects_won"] == {"count": 0, "valued_count": 0, "annualized_value": 0}


def test_a_cleared_status_does_not_break_stage_moves(clean):
    call, factory = clean
    with factory() as db:
        db.add_all([change(4, "lead", 10, datetime(2026, 6, 13, 15), "lead_status", "open", None),
                    change(4, "lead", 11, datetime(2026, 6, 14, 15), "lead_status", "open", "qualified")])
        db.commit()
    report = get(call, f"/api/reports/my/activity?{JUNE}&tz={CHICAGO}")
    assert report["stage_moves"] == [
        {"field": "lead_status", "from": "open", "to": "qualified", "count": 1},
        {"field": "lead_status", "from": "open", "to": None, "count": 1},
    ]


def test_timeline_days_add_up_to_the_event_total(june):
    call, _ = june
    report = get(call, f"/api/reports/my/activity?{JUNE}&tz={CHICAGO}")
    timeline = {day["date"]: day["count"] for day in report["timeline"]}
    assert len(timeline) == 30 and min(timeline) == "2026-06-01" and max(timeline) == "2026-06-30"
    assert sum(timeline.values()) == report["total"] == 6
    assert (timeline["2026-06-10"], timeline["2026-06-11"], timeline["2026-06-12"],
            timeline["2026-06-20"], timeline["2026-06-30"]) == (1, 2, 1, 1, 1)


def test_activity_requires_a_bounded_range(june):
    call, _ = june
    for query in ("", "start_date=2026-06-01", "start_date=2025-01-01&end_date=2026-06-30",
                  f"{JUNE}&page=0", f"{JUNE}&tz=Not/AZone"):
        assert call("GET", f"/api/reports/my/activity?{query}", user=4)[0] == 400, query
    assert call("GET", "/api/reports/my/activity?start_date=2025-07-01&end_date=2026-06-30", user=4)[0] == 200


# 2. pipeline follows the current owner -------------------------------------------------

@pytest.fixture
def pipeline(clean):
    call, factory = clean
    now = datetime.utcnow()
    midnight = today_start()
    with factory() as db:
        db.add_all([
            Lead(id=30, tenant_id=1, created_by=4, assigned_to=4, name="Handed over", lead_status="qualified",
                 created_at=now - timedelta(days=30)),
            Lead(id=40, tenant_id=1, created_by=4, assigned_to=4, name="Quiet lead", lead_status="open",
                 created_at=now - timedelta(days=60)),
            Lead(id=41, tenant_id=1, created_by=4, assigned_to=4, name="Busy lead", lead_status="open",
                 created_at=now - timedelta(days=60)),
            Lead(id=42, tenant_id=1, created_by=4, name="Untouched proposal", lead_status="proposal",
                 created_at=now - timedelta(days=40)),
            Lead(id=43, tenant_id=1, created_by=4, assigned_to=4, name="Won lead", lead_status="won",
                 created_at=now - timedelta(days=60)),
            Lead(id=44, tenant_id=1, created_by=4, assigned_to=4, name="Converted lead", lead_status="open",
                 created_at=now - timedelta(days=60), deleted_at=now),
            Project(id=31, tenant_id=1, created_by=4, assigned_to=4, project_name="Monthly job",
                    project_status="active", project_worth=100, value_type="monthly",
                    created_at=now - timedelta(days=1)),
            Project(id=32, tenant_id=1, created_by=4, project_name="Old pending job", project_status="pending",
                    project_worth=250, value_type="one_time", created_at=now - timedelta(days=100)),
            Project(id=33, tenant_id=1, created_by=4, assigned_to=4, project_name="Completed job",
                    project_status="completed", project_worth=999, created_at=now - timedelta(days=10)),
            Project(id=34, tenant_id=1, created_by=4, assigned_to=4, project_name="Trashed job",
                    project_status="active", project_worth=777, created_at=now - timedelta(days=200),
                    deleted_at=now),
            Project(id=35, tenant_id=1, created_by=4, assigned_to=4, project_name="Cancelled this week",
                    project_status="cancelled", project_worth=50, created_at=now - timedelta(days=60)),
            # Converted but not trashed, converted before this week: not open, not a win this week.
            Lead(id=46, tenant_id=1, created_by=4, assigned_to=4, name="Converted, not trashed",
                 lead_status="open", created_at=now - timedelta(days=60)),
            # Already won before the range; converted this week: a win this week.
            Lead(id=48, tenant_id=1, created_by=4, assigned_to=4, name="Won earlier, converted now",
                 lead_status="won", created_at=now - timedelta(days=60), deleted_at=now),
            # Marked won this week, but converted before the week: listed as marked won, not a win.
            Lead(id=52, tenant_id=1, created_by=4, assigned_to=4, name="Marked won, converted earlier",
                 lead_status="won", created_at=now - timedelta(days=60), deleted_at=now),
        ])
        db.flush()
        db.add_all([
            # Converted at the moment of the lead's open -> won row (as conversion writes both).
            Client(id=45, tenant_id=1, created_by=4, name="From converted lead", source_lead_id=44,
                   converted_on=now - timedelta(minutes=130)),
            Client(id=53, tenant_id=1, created_by=4, name="From lead 52", source_lead_id=52,
                   converted_on=now - timedelta(days=20)),
            Client(id=47, tenant_id=1, created_by=4, name="From lead 46", source_lead_id=46,
                   created_at=now - timedelta(days=20)),
            Client(id=49, tenant_id=1, created_by=4, name="From lead 48", source_lead_id=48,
                   converted_on=now - timedelta(days=2)),
            Interaction(id=100, tenant_id=1, lead_id=40, summary="Twenty days ago",
                        contact_date=midnight - timedelta(days=20) + timedelta(hours=10)),
            Interaction(id=101, tenant_id=1, lead_id=41, summary="Two days ago",
                        contact_date=midnight - timedelta(days=2) + timedelta(hours=10)),
            log(4, ActivityType.created, "lead", 30, now - timedelta(hours=4)),
            change(1, "lead", 30, now - timedelta(minutes=180), "lead_status", "open", "qualified"),
            change(4, "project", 31, now - timedelta(minutes=170), "project_status", "pending", "active"),
            change(5, "lead", 40, now - timedelta(minutes=160), "lead_status", "qualified", "open"),
            change(4, "lead", 43, now - timedelta(minutes=150), "lead_status", "proposal", "won"),
            change(4, "project", 33, now - timedelta(minutes=140), "project_status", "active", "completed"),
            change(4, "lead", 44, now - timedelta(minutes=130), "lead_status", "open", "won"),
            change(4, "project", 34, now - timedelta(minutes=120), "project_status", "active", "lost"),
            change(4, "lead", 40, now - timedelta(minutes=110), "lead_status", None, "open"),
            change(4, "project", 35, now - timedelta(minutes=100), "project_status", "active", "cancelled"),
            change(4, "lead", 52, now - timedelta(minutes=90), "lead_status", "open", "won"),
        ])
        db.commit()
    with factory() as db:
        db.get(Lead, 30).assigned_to = 5  # reassigned from rep 4 to rep 5
        db.commit()
    week = f"start_date={(local_today() - timedelta(days=7)).isoformat()}&end_date={local_today().isoformat()}"
    return call, factory, week


def test_reassigned_record_moves_to_the_new_owner_and_credit_stays(pipeline):
    call, _, week = pipeline
    four = get(call, f"/api/reports/my/pipeline?{week}&tz={CHICAGO}")
    five = get(call, f"/api/reports/my/pipeline?{week}&tz={CHICAGO}", user=5)
    assert four["open_leads_by_stage"] == [{"status": "open", "count": 2}, {"status": "qualified", "count": 0},
                                           {"status": "proposal", "count": 1}]
    assert five["open_leads_by_stage"] == [{"status": "open", "count": 0}, {"status": "qualified", "count": 1},
                                           {"status": "proposal", "count": 0}]
    assert ("lead", 30) not in {(item["type"], item["id"]) for item in four["stale"]}
    # Lead 46 is open and live but converted: neither open nor stale.
    assert ("lead", 46) not in {(item["type"], item["id"]) for item in four["stale"]}
    assert ("lead", 30) in {(item["type"], item["id"]) for item in five["stale"]}
    assert (five["movement"]["forward"], five["movement"]["back"], five["movement"]["won"]) == (1, 0, 0)
    # Rep 4 keeps the activity credit for creating the lead.
    credited = get(call, f"/api/reports/my/activity?{week}&tz={CHICAGO}")
    assert ("lead", 30) in {(e["entity_type"], e["entity_id"]) for e in credited["events"]}
    other = get(call, f"/api/reports/my/activity?{week}&tz={CHICAGO}", user=5)
    assert ("lead", 30) not in {(e["entity_type"], e["entity_id"]) for e in other["events"]}


def test_open_projects_are_annualized_and_movement_is_classified(pipeline):
    call, _, week = pipeline
    report = get(call, f"/api/reports/my/pipeline?{week}&tz={CHICAGO}")
    assert report["value_basis"] == "annualized" and report["tracked_since"].endswith("Z")
    assert report["open_projects_by_status"] == [
        {"status": "active", "count": 1, "annualized_value": 1200.0},
        {"status": "pending", "count": 1, "annualized_value": 250.0},
    ]
    movement = report["movement"]
    # Won: project 33 completed, lead 44 and lead 48 converted this week. Leads 43 and 52 were
    # only marked won this week (52 was converted before it); lead 46 was converted before the
    # week. Lost: live project 35 cancelled (trashed project 34 is not counted).
    assert (movement["forward"], movement["back"], movement["won"], movement["lost"]) == (1, 1, 3, 1)
    assert [(i["record_type"], i["record_id"], i["direction"]) for i in movement["items"]] == [
        ("lead", 52, "marked_won"), ("project", 35, "lost"), ("lead", 44, "converted"),
        ("lead", 44, "marked_won"), ("project", 33, "won"), ("lead", 43, "marked_won"),
        ("lead", 40, "back"), ("project", 31, "forward"), ("lead", 48, "converted")]
    # A conversion is listed as converted and also shows its own open -> won row.
    converted, marked = movement["items"][2], movement["items"][3]
    assert (converted["record_name"], converted["from"], converted["to"], converted["actor_email"]) == (
        "Converted lead", None, "converted", "rep4@example.test")
    assert (marked["from"], marked["to"], marked["actor_email"]) == ("open", "won", "rep4@example.test")
    earlier = movement["items"][8]
    assert (earlier["record_name"], earlier["from"], earlier["to"]) == (
        "Won earlier, converted now", None, "converted")
    back = movement["items"][6]
    assert (back["from"], back["to"], back["actor_email"]) == ("qualified", "open", "rep5@example.test")
    assert all(item["occurred_at"].endswith("Z") for item in movement["items"])


def test_a_won_row_and_a_conversion_by_different_users_are_both_listed(pipeline):
    call, factory, week = pipeline
    converted_at = datetime.utcnow() - timedelta(minutes=80)
    with factory() as db:
        db.add(Lead(id=54, tenant_id=1, created_by=4, assigned_to=4, name="Marked by rep, converted by admin",
                    lead_status="won", created_at=converted_at - timedelta(days=30), deleted_at=converted_at))
        db.flush()
        db.add_all([
            change(4, "lead", 54, converted_at - timedelta(seconds=3), "lead_status", "open", "won"),
            Client(id=55, tenant_id=1, created_by=1, name="From lead 54", source_lead_id=54,
                   converted_on=converted_at),
        ])
        db.commit()
    movement = get(call, f"/api/reports/my/pipeline?{week}&tz={CHICAGO}")["movement"]
    assert movement["won"] == 4  # the fixture's three, plus lead 54 once
    mine = [item for item in movement["items"] if item["record_id"] == 54 and item["record_type"] == "lead"]
    assert [(i["direction"], i["from"], i["actor_email"]) for i in mine] == [
        ("converted", None, "a@example.test"), ("marked_won", "open", "rep4@example.test")]


def test_stale_threshold_defaults_to_14_and_is_adjustable(pipeline):
    call, _, week = pipeline
    report = get(call, f"/api/reports/my/pipeline?{week}&tz={CHICAGO}")
    assert report["stale_days"] == 14
    stale = report["stale"]
    assert [(item["type"], item["id"]) for item in stale] == [("project", 32), ("lead", 42), ("lead", 40)]
    quiet = stale[2]
    assert quiet["days_since"] == 20
    assert quiet["last_interaction"] == (today_start() - timedelta(days=20) + timedelta(hours=10)).isoformat()
    assert stale[1]["last_interaction"] is None and stale[1]["days_since"] >= 39
    thirty = get(call, f"/api/reports/my/pipeline?{week}&tz={CHICAGO}&stale_days=30")["stale"]
    assert [(item["type"], item["id"]) for item in thirty] == [("project", 32), ("lead", 42)]
    fifty = get(call, f"/api/reports/my/pipeline?{week}&tz={CHICAGO}&stale_days=50")["stale"]
    assert [(item["type"], item["id"]) for item in fifty] == [("project", 32)]
    for bad in ("0", "366", "-1", "abc"):
        assert call("GET", f"/api/reports/my/pipeline?stale_days={bad}", user=4)[0] == 400, bad


# 3. follow-ups due and overdue ---------------------------------------------------------

def test_follow_ups_due_and_overdue_are_scoped_to_the_reps_records(clean):
    call, factory = clean
    midnight = today_start()
    contact = midnight - timedelta(days=10)
    with factory() as db:
        db.add_all([
            Lead(id=50, tenant_id=1, created_by=4, assigned_to=4, name="Rep four follow-ups"),
            Lead(id=51, tenant_id=1, created_by=5, assigned_to=5, name="Rep five follow-ups"),
            Client(id=70, tenant_id=1, created_by=4, name="Unassigned client of rep four"),
            Client(id=72, tenant_id=1, created_by=4, assigned_to=4, name="Trashed client",
                   deleted_at=datetime.utcnow()),
        ])
        db.flush()
        db.add(Project(id=71, tenant_id=1, created_by=4, assigned_to=4, client_id=72,
                       project_name="Under a trashed client", project_status="active"))
        db.flush()

        def follow_up(id, when, status=FollowUpStatus.pending, **parent):
            return Interaction(id=id, tenant_id=1, summary=f"Synthetic {id}", contact_date=contact,
                               follow_up=when, followup_status=status, **parent)

        db.add_all([
            follow_up(60, midnight + timedelta(days=2, hours=10), lead_id=50, interaction_type="call"),
            follow_up(61, midnight - timedelta(days=3) + timedelta(hours=9), lead_id=50),
            follow_up(62, midnight + timedelta(days=1), FollowUpStatus.completed, lead_id=50),
            follow_up(63, midnight + timedelta(days=1), lead_id=51),
            follow_up(64, midnight + timedelta(days=8), lead_id=50),
            follow_up(65, midnight + timedelta(hours=12), client_id=70),
            follow_up(66, midnight + timedelta(days=1), project_id=71),
            follow_up(67, midnight - timedelta(days=2), FollowUpStatus.rescheduled, lead_id=50),
        ])
        db.commit()
    report = get(call, f"/api/reports/my/pipeline?tz={CHICAGO}")
    assert [item["interaction_id"] for item in report["follow_ups_due"]] == [65, 60]
    assert [item["interaction_id"] for item in report["follow_ups_overdue"]] == [61]
    first, second = report["follow_ups_due"]
    assert (first["parent_type"], first["parent_id"], first["parent_name"]) == (
        "client", 70, "Unassigned client of rep four")
    assert second["follow_up"] == (midnight + timedelta(days=2, hours=10)).isoformat()
    assert not second["follow_up"].endswith("Z")
    assert (second["interaction_type"], second["parent_type"], second["parent_id"]) == ("call", "lead", 50)
    other = get(call, f"/api/reports/my/pipeline?tz={CHICAGO}", user=5)
    assert [item["interaction_id"] for item in other["follow_ups_due"]] == [63]
    assert other["follow_ups_overdue"] == []


# 4. coverage ---------------------------------------------------------------------------

def test_coverage_buckets_and_ordering(clean):
    call, factory = clean
    midnight = today_start()
    now = datetime.utcnow()

    def ago(days):
        return midnight - timedelta(days=days) + timedelta(hours=10)

    with factory() as db:
        db.add_all([
            Client(id=80, tenant_id=1, created_by=4, assigned_to=4, name="Recent"),
            Client(id=81, tenant_id=1, created_by=4, assigned_to=4, name="Forty five"),
            Client(id=82, tenant_id=1, created_by=4, name="Seventy five, unassigned"),
            Client(id=83, tenant_id=1, created_by=4, assigned_to=4, name="Recent through a project"),
            Client(id=84, tenant_id=1, created_by=4, assigned_to=4, name="Old, trashed project recent"),
            Client(id=85, tenant_id=1, created_by=4, assigned_to=4, name="Never contacted"),
            Client(id=86, tenant_id=1, created_by=5, assigned_to=5, name="Rep five client"),
            Client(id=87, tenant_id=1, created_by=4, assigned_to=4, name="Trashed client", deleted_at=now),
            Client(id=88, tenant_id=1, created_by=4, assigned_to=5, name="Entered by four, assigned to five"),
        ])
        db.flush()
        db.add_all([
            Project(id=90, tenant_id=1, created_by=4, client_id=83, project_name="Live", project_status="active"),
            Project(id=91, tenant_id=1, created_by=4, client_id=84, project_name="Trashed",
                    project_status="active", deleted_at=now),
        ])
        db.flush()
        db.add_all([
            Interaction(id=200, tenant_id=1, client_id=80, summary="Synthetic", contact_date=ago(10)),
            Interaction(id=201, tenant_id=1, client_id=81, summary="Synthetic", contact_date=ago(45)),
            Interaction(id=202, tenant_id=1, client_id=82, summary="Synthetic", contact_date=ago(75)),
            Interaction(id=203, tenant_id=1, client_id=83, summary="Synthetic", contact_date=ago(200)),
            Interaction(id=204, tenant_id=1, project_id=90, summary="Synthetic", contact_date=ago(5)),
            Interaction(id=205, tenant_id=1, client_id=84, summary="Synthetic", contact_date=ago(120)),
            Interaction(id=206, tenant_id=1, project_id=91, summary="Synthetic", contact_date=ago(3)),
            Interaction(id=207, tenant_id=1, client_id=86, summary="Synthetic", contact_date=ago(100)),
        ])
        db.commit()
    report = get(call, f"/api/reports/my/coverage?tz={CHICAGO}")
    assert (report["user_id"], report["timezone"], report["as_of"]) == (4, CHICAGO, local_today().isoformat())
    assert report["total_clients"] == 6
    assert report["buckets"] == {"days_30_59": 1, "days_60_89": 1, "days_90_plus": 1, "never": 1}
    assert [(c["client_id"], c["days_since"]) for c in report["clients"]] == [
        (85, None), (84, 120), (82, 75), (81, 45)]
    assert report["clients"][0]["last_interaction"] is None
    assert report["clients"][1]["last_interaction"] == ago(120).isoformat()


# 5. access -----------------------------------------------------------------------------

MY_PATHS = (f"/api/reports/my/activity?{JUNE}", "/api/reports/my/pipeline", "/api/reports/my/coverage")


def with_user(path, user_id):
    return f"{path}{'&' if '?' in path else '?'}user_id={user_id}"


def test_reps_see_only_themselves_and_admins_pick_a_same_company_user(clean):
    call, _ = clean
    for path in MY_PATHS:
        assert get(call, path)["user_id"] == 4
        assert get(call, with_user(path, 4))["user_id"] == 4
        assert call("GET", with_user(path, 5), user=4)[0] == 403, path
        assert call("GET", with_user(path, 1), user=4)[0] == 403, path
        assert call("GET", with_user(path, 2), user=4)[0] == 403, path  # another company's user
        chosen = get(call, with_user(path, 4), user=1)
        assert (chosen["user_id"], chosen["email"]) == (4, "rep4@example.test")
        assert get(call, path, user=1)["user_id"] == 1
        for bad in (2, 999, "abc"):  # another company's user, a missing user, not a user id
            assert call("GET", with_user(path, bad), user=1)[0] == 400, (path, bad)


def test_admin_report_endpoints_still_refuse_reps(clean):
    call, _ = clean
    for path in ("/api/reports", "/api/reports/pipeline", "/api/reports/sales-activity",
                 "/api/reports/follow-ups", "/api/reports/user-activity", "/api/reports/revenue-forecast"):
        assert call("GET", path, user=4)[0] == 403, path
