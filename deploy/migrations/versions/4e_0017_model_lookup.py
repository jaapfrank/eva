"""Locate model receipts without scanning every conversation in the installation."""

from alembic import op

revision = "4e_0017_model_lookup"
down_revision = "4e_0016_sensor_inbox"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL ROLE eva_migrator")
    op.execute("SET LOCAL lock_timeout = '3s'")
    # Fresh installations already create current metadata in the timeline migration.
    # A generated key works with RLS without changing permissions on JSON operators.
    op.execute("""
        ALTER TABLE eva_core.operational_events ADD COLUMN IF NOT EXISTS
        model_message_key text COLLATE "C" GENERATED ALWAYS AS (
            CASE WHEN event_type IN ('CONVERSATION_MODEL_ADMITTED','CONVERSATION_MODEL_RECORDED')
            THEN left(payload->'data'->>'message_id', 120) END
        ) STORED
    """)
    op.execute("""
        CREATE INDEX IF NOT EXISTS ix_operational_events__model_message
        ON eva_core.operational_events (tenant_id, installation_id, model_message_key)
        WHERE model_message_key IS NOT NULL
    """)


def downgrade() -> None:
    op.execute("SET LOCAL ROLE eva_migrator")
    op.execute("ALTER TABLE eva_core.operational_events DROP COLUMN model_message_key")
