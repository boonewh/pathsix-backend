"""R-2: stage moves, assignments and follow-up outcomes are recorded as change rows.

Synthetic data only. Each test names the brief's acceptance criterion (r2-brief.md).
"""
import json
import os
from datetime import datetime, timedelta

import pytest

from test_security_boundaries import crm
from test_mcp_reads import oauth
from test_mcp_record_updates import updater, token, propose, approve
from app.services.database_context import bind_principal
from app.utils import auth_utils
from app.models import ActivityLog, Client, Interaction, Lead, Project, User
from app.services.leads import LeadService
from app.schemas.leads import LeadUpdateSchema
from app.services.principal import Principal
from app.utils.sales_activity_report import build_report


def changes(factory, **filters):
    with factory() as db:
        query = db.query(ActivityLog).filter(ActivityLog.change_field.isnot(None))
        for key, value in filters.items():
            query = query.filter(getattr(ActivityLog, key) == value)
        return [(r.entity_type, r.entity_id, r.change_field, r.old_value, r.new_value, r.user_id, r.tenant_id, r.due_at)
                for r in query.order_by(ActivityLog.id)]


@pytest.fixture
def team(crm):
    call, factory, app = crm
    with factory() as db:
        db.add(User(id=4, tenant_id=1, email="rep@example.test", password_hash="unused"))
        db.commit()
    return call, factory


# 1. lead status ----------------------------------------------------------------------

def test_lead_status_change_writes_one_row_and_no_op_writes_none(team):
    call, factory = team
    assert call("PUT", "/api/leads/1", {"lead_status": "qualified"})[0] == 200
    assert call("PUT", "/api/leads/1", {"lead_status": "qualified"})[0] == 200  # unchanged
    assert call("PUT", "/api/leads/1", {"notes": "Only notes"})[0] == 200
    rows = changes(factory, change_field="lead_status")
    assert rows == [("lead", 1, "lead_status", "open", "qualified", 1, 1, None)]


def test_prior_value_is_right_even_when_the_attribute_was_never_loaded(team):
    _, factory = team
    with factory() as db:
        db.get(Lead, 1).lead_status = "proposal"
        db.commit()
    with factory() as db:
        bind_principal(db, Principal(1, 1, frozenset({"admin"})))
        lead = db.get(Lead, 1)
        db.expire(lead)
        lead.lead_status = "lost"  # set without loading: active history must fetch the prior value
        db.commit()
    assert changes(factory, change_field="lead_status")[-1][3:5] == ("proposal", "lost")


# 2. assignments and creation -----------------------------------------------------------

def test_assignments_on_lead_client_and_project_write_rows(team):
    call, factory = team
    assert call("PUT", "/api/leads/1/assign", {"assigned_to": 4})[0] == 200
    assert call("PUT", "/api/clients/1/assign", {"assigned_to": 4})[0] == 200
    assert call("PUT", "/api/projects/1/assign", {"assigned_to": 4})[0] == 200
    rows = changes(factory, change_field="assigned_to")
    assert [(r[0], r[1], r[3], r[4]) for r in rows] == [("lead", 1, None, "4"), ("client", 1, None, "4"),
                                                        ("project", 1, None, "4")]


def test_creation_records_the_initial_status_and_assignee(team):
    call, factory = team
    status, raw = call("POST", "/api/projects", {"project_name": "Synthetic job", "project_status": "active",
                                                  "client_id": 1})
    assert status in (200, 201), raw
    project_id = json.loads(raw)["id"]
    rows = changes(factory, entity_type="project", entity_id=project_id)
    assert ("project", project_id, "project_status", None, "active") in [r[:5] for r in rows]


# 3. follow-ups -----------------------------------------------------------------------

def test_completing_and_rescheduling_follow_ups_record_the_due_time(team):
    call, factory = team
    due = datetime(2026, 9, 10)  # the fixture's follow-up for interaction 1
    assert call("PUT", "/api/interactions/1", {"follow_up": "2026-09-12T15:00:00"})[0] == 200
    assert call("PUT", "/api/interactions/1/complete")[0] == 200
    rows = changes(factory, entity_type="interaction", entity_id=1)
    assert [(r[2], r[3], r[4], r[7]) for r in rows] == [
        ("follow_up", due.isoformat(), "2026-09-12T15:00:00", due),
        ("followup_status", "pending", "completed", datetime(2026, 9, 12, 15)),
    ]


def test_completion_with_a_date_move_keeps_the_due_time_in_effect_before_the_save(team):
    """due_at is always the follow-up time that was due before this save."""
    call, factory = team
    assert call("PUT", "/api/interactions/1", {"followup_status": "completed",
                                               "follow_up": "2026-09-15T10:00:00"})[0] == 200
    rows = changes(factory, entity_type="interaction", entity_id=1)
    assert [(r[2], r[4], r[7]) for r in rows] == [("followup_status", "completed", datetime(2026, 9, 10))]


def test_one_save_that_changes_status_and_date_is_one_row(team):
    call, factory = team
    assert call("PUT", "/api/interactions/1", {"followup_status": "rescheduled",
                                               "follow_up": "2026-09-20T09:00:00"})[0] == 200
    rows = changes(factory, entity_type="interaction", entity_id=1)
    assert [(r[2], r[3], r[4], r[7]) for r in rows] == [
        ("followup_status", "pending", "rescheduled", datetime(2026, 9, 10))]


def test_scheduling_a_new_follow_up_is_not_an_outcome(team):
    call, factory = team
    status, raw = call("POST", "/api/interactions", {"client_id": 1, "summary": "Synthetic call",
                                                     "contact_date": "2026-11-01T10:00:00",
                                                     "follow_up": "2026-11-05T10:00:00"})
    assert status in (200, 201), raw
    assert changes(factory, entity_type="interaction") == []


# 4. conversion ------------------------------------------------------------------------

def test_conversion_records_the_lead_becoming_won_once(team):
    call, factory = team
    status, raw = call("POST", "/api/clients", {"name": "Converted synthetic", "source_lead_id": 1})
    assert status in (200, 201), raw
    lead_rows = changes(factory, entity_type="lead", entity_id=1, change_field="lead_status")
    assert [(r[3], r[4]) for r in lead_rows] == [("open", "won")]
    # Converting again is refused, so nothing more is recorded.
    call("POST", "/api/clients", {"name": "Again", "source_lead_id": 1})
    assert len(changes(factory, entity_type="lead", entity_id=1, change_field="lead_status")) == 1


def test_an_already_won_lead_records_nothing_on_conversion(team):
    call, factory = team
    with factory() as db:
        db.get(Lead, 1).lead_status = "won"
        db.commit()
    assert call("POST", "/api/clients", {"name": "Converted synthetic", "source_lead_id": 1})[0] in (200, 201)
    assert changes(factory, entity_type="lead", entity_id=1, change_field="lead_status") == []


# 5. connector-style writes carry the acting user ----------------------------------------

def test_an_approved_connector_update_is_recorded_for_the_approving_user(updater):
    raw = token(updater)
    proposed = propose(updater, raw, "lead", 1, {"lead_status": "qualified"})
    assert not proposed.get("isError"), proposed
    assert not approve(updater, raw, "lead", proposed).get("isError")
    with updater.admin() as db:
        rows = db.query(ActivityLog).filter(ActivityLog.change_field == "lead_status").all()
        assert [(r.entity_id, r.old_value, r.new_value, r.user_id, r.tenant_id) for r in rows] == [
            (1, "open", "qualified", 1, 1)]


def test_connector_update_refuses_interaction_type(updater):
    raw = token(updater)
    assert propose(updater, raw, "interaction", 1, {"interaction_type": "call"})["isError"]


def test_writes_without_a_principal_record_nothing(team):
    _, factory = team
    with factory() as db:  # e.g. a seed or repair script
        db.get(Lead, 1).lead_status = "qualified"
        db.commit()
    assert changes(factory) == []


def test_a_rolled_back_change_leaves_no_row(team):
    _, factory = team
    with factory() as db:
        LeadService(db, Principal(1, 1, frozenset({"admin"}))).update(1, LeadUpdateSchema(lead_status="lost"))
        db.rollback()
    assert changes(factory) == []


# 6. sales activity does not double count ----------------------------------------------------

def test_sales_activity_counts_and_lists_ignore_change_rows(team):
    call, factory = team
    with factory() as db:
        before = build_report(db, 1)
    assert call("PUT", "/api/leads/1", {"lead_status": "qualified"})[0] == 200
    with factory() as db:
        after = build_report(db, 1)
        assert after["total"] == before["total"] + 1  # one edit, not two
        mine = next(u for u in after["users"] if u["user_id"] == 1)
        assert mine["edits"] == next(u for u in before["users"] if u["user_id"] == 1)["edits"] + 1
        assert db.query(ActivityLog).filter(ActivityLog.change_field.isnot(None)).count() == 1


# 7. interaction type -------------------------------------------------------------------------

def test_interaction_type_saves_validates_and_is_returned(team):
    call, factory = team
    base = {"client_id": 1, "summary": "Synthetic", "contact_date": "2026-11-01T10:00:00"}
    status, raw = call("POST", "/api/interactions", {**base, "interaction_type": "meeting"})
    assert status in (200, 201), raw
    new_id = json.loads(raw)["id"]
    assert call("POST", "/api/interactions", {**base, "interaction_type": "fax"})[0] == 400
    assert call("PUT", f"/api/interactions/{new_id}", {"interaction_type": ""})[0] == 200
    with factory() as db:
        assert db.get(Interaction, new_id).interaction_type is None
    assert call("PUT", f"/api/interactions/{new_id}", {"interaction_type": "call"})[0] == 200
    listed = json.loads(call("GET", "/api/interactions/")[1])["interactions"]
    assert next(i for i in listed if i["id"] == new_id)["interaction_type"] == "call"


# 9. tenant scope -----------------------------------------------------------------------------

@pytest.mark.skipif(not os.getenv("SECURITY_TEST_DATABASE_URL") or not os.getenv("SECURITY_TEST_ROLE"),
                    reason="row-level security needs the PostgreSQL runtime role")
def test_each_company_sees_only_its_own_change_rows_under_row_security(team):
    call, factory = team
    assert call("PUT", "/api/leads/2", {"lead_status": "qualified"}, user=2)[0] == 200
    assert call("PUT", "/api/leads/1", {"lead_status": "proposal"})[0] == 200
    for user, tenant in ((1, 1), (2, 2)):
        with auth_utils.SessionLocal() as db:  # the restricted runtime role
            bind_principal(db, Principal(user, tenant, frozenset({"admin"})))
            seen = db.query(ActivityLog.tenant_id).filter(ActivityLog.change_field.isnot(None)).all()
            assert seen and {row.tenant_id for row in seen} == {tenant}


def test_change_rows_belong_to_the_changed_records_tenant(team):
    call, factory = team
    assert call("PUT", "/api/leads/2", {"lead_status": "qualified"}, user=2)[0] == 200
    assert call("PUT", "/api/leads/1", {"lead_status": "proposal"})[0] == 200
    rows = changes(factory, change_field="lead_status")
    assert {(r[1], r[6]) for r in rows} == {(2, 2), (1, 1)}
