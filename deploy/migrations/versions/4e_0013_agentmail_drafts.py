"""Add short-lived owner-private AgentMail draft state to the existing Core database."""
from alembic import op

from eva.adapters.postgres.current_catalog import agentmail_drafts

revision = "4e_0013_agentmail_drafts"
down_revision = "4e_0012_conversation_source_lock"
branch_labels = None
depends_on = None

_SCOPE = """
    tenant_id = NULLIF(current_setting('eva.tenant_id', true), '')::uuid
    AND installation_id = NULLIF(current_setting('eva.installation_id', true), '')::uuid
    AND principal_id = NULLIF(current_setting('eva.agentmail_principal_id', true), '')::uuid
"""


def upgrade():
    op.execute("SET LOCAL ROLE eva_migrator")
    agentmail_drafts.create(op.get_bind())
    op.execute("ALTER TABLE eva_core.agentmail_drafts ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE eva_core.agentmail_drafts FORCE ROW LEVEL SECURITY")
    op.execute("REVOKE ALL ON eva_core.agentmail_drafts FROM PUBLIC")
    op.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON eva_core.agentmail_drafts TO eva_runtime")
    op.execute(f"CREATE POLICY agentmail_drafts_owner ON eva_core.agentmail_drafts "
               f"TO eva_runtime USING ({_SCOPE}) WITH CHECK ({_SCOPE})")


def downgrade():
    op.execute("SET LOCAL ROLE eva_migrator")
    op.drop_table("agentmail_drafts", schema="eva_core")
