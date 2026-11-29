"""Rehearse the activity change-fields migration on a database at its predecessor.

Self-contained, like test_contacts_unified_migration: a fresh schema holding the
two CRM tables this migration alters, stamped at down_revision.
"""
import os
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import DBAPIError

from migrations.versions import activity_change_fields
from migrations.versions.activity_change_fields import down_revision, reconcile, revision


@pytest.fixture
def legacy():
    url = os.getenv('SECURITY_TEST_DATABASE_URL')
    if not url or not os.getenv('SECURITY_TEST_ROLE'):
        pytest.skip('Requires PostgreSQL restricted role')
    engine = create_engine(url, hide_parameters=True)
    schema = 'security_test_' + uuid4().hex
    with engine.begin() as c:
        c.execute(text(f'CREATE SCHEMA "{schema}"'))
        c.execute(text(f'SET LOCAL search_path="{schema}"'))
        c.execute(text('CREATE TABLE alembic_version (version_num varchar(32) PRIMARY KEY)'))
        c.execute(text('INSERT INTO alembic_version VALUES (:head)'), {'head': down_revision})
        c.execute(text("""CREATE TABLE activity_logs (id serial PRIMARY KEY, tenant_id integer NOT NULL,
            user_id integer NOT NULL, action varchar(20) NOT NULL, entity_type varchar(50) NOT NULL,
            entity_id integer NOT NULL, timestamp timestamp, description text)"""))
        c.execute(text("""CREATE TABLE interactions (id serial PRIMARY KEY, tenant_id integer NOT NULL,
            client_id integer, summary varchar(255), followup_status varchar(20) NOT NULL)"""))
        c.execute(text("INSERT INTO activity_logs (tenant_id, user_id, action, entity_type, entity_id, timestamp) "
                       "VALUES (1, 1, 'edited', 'lead', 1, now())"))
    try:
        yield engine, schema
    finally:
        with engine.begin() as c:
            c.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        engine.dispose()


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
        # Existing rows keep NULL change columns.
        assert c.execute(text('SELECT change_field FROM activity_logs')).scalar_one() is None
        c.execute(text("INSERT INTO interactions (tenant_id, client_id, summary, followup_status, interaction_type) "
                       "VALUES (1, 1, 'Synthetic call', 'pending', 'call')"))
        with pytest.raises(DBAPIError) as bad:
            with c.begin_nested():
                c.execute(text("INSERT INTO interactions (tenant_id, client_id, summary, followup_status, interaction_type) "
                               "VALUES (1, 1, 'Synthetic fax', 'pending', 'fax')"))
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


def test_follows_the_contacts_migration():
    assert down_revision == 'contacts_unified'
