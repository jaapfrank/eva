"""Keep unselected Home Assistant observations outside the append-only journal."""
from alembic import op

from eva.adapters.postgres.sensor_inbox import inbox

revision = "4e_0016_sensor_inbox"
down_revision = "4e_0015_proactive_feedback"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL ROLE eva_migrator")
    inbox.create(bind=op.get_bind())
    op.execute("ALTER TABLE eva_core.sensor_inbox ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE eva_core.sensor_inbox FORCE ROW LEVEL SECURITY")
    op.execute("REVOKE ALL ON eva_core.sensor_inbox FROM PUBLIC, eva_runtime, eva_dbos")
    op.execute("GRANT SELECT, INSERT, DELETE, UPDATE (pending) ON eva_core.sensor_inbox TO eva_runtime")
    op.execute("""
        CREATE POLICY sensor_inbox_scope ON eva_core.sensor_inbox FOR ALL TO eva_runtime
        USING (tenant_id = NULLIF(current_setting('eva.tenant_id', true), '')::uuid
          AND installation_id = NULLIF(current_setting('eva.installation_id', true), '')::uuid)
    """)


def downgrade() -> None:
    op.execute("SET LOCAL ROLE eva_migrator")
    op.drop_table("sensor_inbox", schema="eva_core")
