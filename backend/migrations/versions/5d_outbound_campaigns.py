"""Add the tenant-scoped simulated outbound queue."""
import sqlalchemy as sa
from alembic import op

revision = "5d_outbound_campaigns"
down_revision = "5c_mock_telephony"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("calls", sa.Column("mock_outbound", sa.Boolean(), server_default=sa.false(), nullable=False))
    op.create_table(
        "outbound_campaigns",
        sa.Column("organization_id", sa.Uuid(), sa.ForeignKey("organizations.id"), primary_key=True),
        sa.Column("agent_id", sa.Uuid()),
        sa.Column("state", sa.String(12), nullable=False),
        sa.Column("mode", sa.String(10), nullable=False),
        sa.Column("max_attempts", sa.SmallInteger(), nullable=False),
        sa.CheckConstraint("state IN ('draft','running','paused','stopped','completed')", name="ck_outbound_campaign_state"),
        sa.CheckConstraint("mode IN ('scripted','voice') AND max_attempts BETWEEN 1 AND 4", name="ck_outbound_campaign_settings"),
        sa.ForeignKeyConstraint(["organization_id", "agent_id"], ["agents.organization_id", "agents.id"],
                                name="fk_outbound_campaign_agent_same_org"),
    )
    op.create_table(
        "outbound_contacts",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("organization_id", sa.Uuid(), sa.ForeignKey("outbound_campaigns.organization_id"), nullable=False),
        sa.Column("extension", sa.String(4), nullable=False),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("scenario", sa.String(12), nullable=False),
        sa.Column("state", sa.String(12), nullable=False),
        sa.Column("attempts", sa.SmallInteger(), nullable=False),
        sa.Column("call_id", sa.Uuid()),
        sa.Column("available_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("removed_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("organization_id", "extension"),
        sa.CheckConstraint("extension ~ '^[0-9]{4}$' AND scenario IN ('answer','no_answer','retry_once')",
                           name="ck_outbound_contact_simulation"),
        sa.CheckConstraint("state IN ('queued','retry','waiting','in_progress','completed','failed','cancelled') "
                           "AND attempts BETWEEN 0 AND 4", name="ck_outbound_contact_state"),
        sa.ForeignKeyConstraint(["organization_id", "call_id"], ["calls.organization_id", "calls.id"],
                                name="fk_outbound_contact_call_same_org"),
    )
    op.create_index("ix_outbound_contact_queue", "outbound_contacts",
                    ["organization_id", "state", "available_at", "created_at"])
    op.create_index("ux_outbound_contact_active", "outbound_contacts", ["organization_id"], unique=True,
                    postgresql_where=sa.text("state IN ('waiting','in_progress')"))


def downgrade():
    op.drop_table("outbound_contacts")
    op.drop_table("outbound_campaigns")
    op.drop_column("calls", "mock_outbound")
