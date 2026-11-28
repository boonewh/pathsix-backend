"""Rehearse the activity change-fields migration on a database at mcp_record_updates."""
import os
from pathlib import Path
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text, inspect
from sqlalchemy.exc import DBAPIError
from test_mcp_record_updates_migration import legacy as updates_legacy, upgrade as updates_upgrade
from test_mcp_record_creation_migration import legacy as creation_legacy
from test_mcp_published_scopes_migration import legacy as scopes_legacy
from test_ai_connection_idle_migration import legacy as idle_legacy
from test_mcp_client_registration_migration import legacy as registration_legacy
from test_mcp_lead_migration import legacy as lead_legacy
from test_mcp_audit_migration import legacy as audit_legacy
from test_oauth_migration import consent_legacy, legacy as oauth_legacy
from migrations.versions.activity_change_fields import revision, down_revision, reconcile
from migrations.versions import activity_change_fields


@pytest.fixture
def legacy(updates_legacy):
    engine, schema = updates_legacy
    updates_upgrade(engine, schema)
    return engine, schema


def upgrade(engine, schema):
    with engine.begin() as c:
        c.execute(text(f'SET LOCAL search_path="{schema}"'))
        root = Path(activity_change_fields.__file__).resolve().parents[2]
        cfg = Config(str(root / 'alembic.ini'))
        cfg.set_main_option('script_location', str(root / 'migrations'))
        cfg.attributes.update(connection=c, version_table_schema=schema, runtime_role=os.environ['SECURITY_TEST_ROLE'])
        command.upgrade(cfg, revision)


def test_columns_and_kind_check_are_added(legacy):
    engine, schema = legacy
    upgrade(engine, schema)
    with engine.connect() as c:
        c.execute(text(f'SET LOCAL search_path="{schema}"'))
        assert c.execute(text('SELECT version_num FROM alembic_version')).scalar_one() == revision
        logs = {col['name'] for col in inspect(c).get_columns('activity_logs', schema=schema)}
        assert {'change_field', 'old_value', 'new_value', 'due_at'} <= logs
        assert 'interaction_type' in {col['name'] for col in inspect(c).get_columns('interactions', schema=schema)}
        tenant = c.execute(text('SELECT tenant_id FROM users WHERE id=1')).scalar_one()
        client = c.execute(text("INSERT INTO clients (tenant_id, created_by, name, created_at) "
                                "VALUES (:t, 1, 'Synthetic client', now()) RETURNING id"), {'t': tenant}).scalar_one()
        c.execute(text("INSERT INTO interactions (tenant_id, client_id, summary, followup_status, interaction_type) "
                       "VALUES (:t, :c, 'Synthetic call', 'pending', 'call')"), {'t': tenant, 'c': client})
        with pytest.raises(DBAPIError) as bad:
            with c.begin_nested():
                c.execute(text("INSERT INTO interactions (tenant_id, client_id, summary, followup_status, interaction_type) "
                               "VALUES (:t, :c, 'Synthetic fax', 'pending', 'fax')"), {'t': tenant, 'c': client})
        assert bad.value.orig.pgcode == '23514'


def test_refuses_to_run_twice_and_preserves_revision(legacy):
    engine, schema = legacy
    upgrade(engine, schema)
    with engine.begin() as c:
        with pytest.raises(RuntimeError):
            reconcile(c, schema)
    with engine.connect() as c:
        c.execute(text(f'SET LOCAL search_path="{schema}"'))
        assert c.execute(text('SELECT version_num FROM alembic_version')).scalar_one() == revision


def test_follows_the_current_head():
    assert down_revision == 'mcp_record_updates'
