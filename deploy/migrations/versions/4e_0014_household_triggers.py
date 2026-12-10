"""Add `eva_core.household_triggers` table for EvaHeartbeat (#101)."""
from alembic import op

from eva.adapters.postgres.current_catalog import household_triggers

revision = "4e_0014_household_triggers"
down_revision = "4e_0013_agentmail_drafts"
branch_labels = None
depends_on = None

_SCOPE = """
    tenant_id = NULLIF(current_setting('eva.tenant_id', true), '')::uuid
    AND installation_id = NULLIF(current_setting('eva.installation_id', true), '')::uuid
"""


def upgrade():
    op.execute("SET LOCAL ROLE eva_migrator")
    household_triggers.create(op.get_bind())
    op.execute("ALTER TABLE eva_core.household_triggers ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE eva_core.household_triggers FORCE ROW LEVEL SECURITY")
    op.execute("REVOKE ALL ON eva_core.household_triggers FROM PUBLIC")
    op.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON eva_core.household_triggers TO eva_runtime")
    op.execute(
        f"CREATE POLICY household_triggers_scope ON eva_core.household_triggers "
        f"TO eva_runtime USING ({_SCOPE}) WITH CHECK ({_SCOPE})"
    )


def downgrade():
    op.execute("SET LOCAL ROLE eva_migrator")
    op.drop_table("household_triggers", schema="eva_core")
