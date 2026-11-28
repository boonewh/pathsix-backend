"""Record tracked field changes in the activity log, and an optional interaction kind.

activity_logs gains change_field, old_value, new_value and due_at (all nullable,
no defaults, so no table rewrite). Existing grants and forced tenant row security
on activity_logs and interactions cover the new columns. History before this
migration cannot be reconstructed; reports say "tracked since".
"""
from alembic import op
from sqlalchemy import text, inspect

revision = 'activity_change_fields'
down_revision = 'mcp_record_updates'
branch_labels = depends_on = None

LOG_COLUMNS = ('change_field', 'old_value', 'new_value', 'due_at')


def reconcile(connection, schema):
    if connection.dialect.name != 'postgresql':
        raise RuntimeError('PostgreSQL required')
    connection.execute(text("SET LOCAL lock_timeout='5s'"))
    connection.execute(text("SET LOCAL statement_timeout='60s'"))
    columns = inspect(connection)
    existing_logs = {c['name'] for c in columns.get_columns('activity_logs', schema=schema)}
    existing_interactions = {c['name'] for c in columns.get_columns('interactions', schema=schema)}
    if existing_logs.intersection(LOG_COLUMNS) or 'interaction_type' in existing_interactions:
        raise RuntimeError('Existing change columns require review')
    q = connection.dialect.identifier_preparer.quote
    table = lambda name: f'{q(schema)}.{q(name)}'
    connection.execute(text(f'''ALTER TABLE {table("activity_logs")}
        ADD COLUMN change_field varchar(30),
        ADD COLUMN old_value varchar(64),
        ADD COLUMN new_value varchar(64),
        ADD COLUMN due_at timestamp'''))
    # Reports read change rows by tenant, field and time.
    connection.execute(text(f'''CREATE INDEX ix_activity_logs_changes
        ON {table("activity_logs")} (tenant_id, change_field, timestamp) WHERE change_field IS NOT NULL'''))
    connection.execute(text(f'ALTER TABLE {table("interactions")} ADD COLUMN interaction_type varchar(20)'))
    # The new column is empty, so validating the constraint scans nothing material.
    connection.execute(text(f'''ALTER TABLE {table("interactions")} ADD CONSTRAINT ck_interactions_interaction_type
        CHECK (interaction_type IN ('call','meeting','email','text','other'))'''))


def upgrade():
    connection = op.get_bind()
    reconcile(connection, connection.execute(text('SELECT current_schema()')).scalar_one())


def downgrade():
    raise RuntimeError('Preserve recorded change history; use a reviewed migration')
