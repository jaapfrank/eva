"""Add `eva_core.proactive_feedback` table for Calm 5-Tier Escalation & Implicit-Ignore Bandit (#102)."""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

from eva.adapters.postgres.proactive_feedback import proactive_feedback_table

revision = "4e_0015_proactive_feedback"
down_revision = "4e_0014_household_triggers"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL ROLE eva_migrator")
    bind = op.get_bind()
    metadata = sa.MetaData()
    table = proactive_feedback_table(metadata)
    table.create(bind=bind, checkfirst=True)
    op.execute("ALTER TABLE eva_core.proactive_feedback ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE eva_core.proactive_feedback FORCE ROW LEVEL SECURITY")
    op.execute("REVOKE ALL ON TABLE eva_core.proactive_feedback FROM PUBLIC")
    op.execute(
        "GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE eva_core.proactive_feedback TO eva_runtime"
    )
    op.execute(
        """
        CREATE POLICY eva_proactive_feedback_scope ON eva_core.proactive_feedback
        FOR ALL TO eva_runtime
        USING (
            tenant_id = NULLIF(current_setting('eva.tenant_id', true), '')::uuid
            AND installation_id = NULLIF(current_setting('eva.installation_id', true), '')::uuid
        )
        WITH CHECK (
            tenant_id = NULLIF(current_setting('eva.tenant_id', true), '')::uuid
            AND installation_id = NULLIF(current_setting('eva.installation_id', true), '')::uuid
        )
        """
    )


def downgrade() -> None:
    op.execute("SET LOCAL ROLE eva_migrator")
    op.drop_table("proactive_feedback", schema="eva_core")
