"""Sandbox destination registry and persistent one-attempt campaigns."""
import sqlalchemy as sa
from alembic import op

revision = "5e_sandbox_campaigns"
down_revision = "5d_outbound_campaigns"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("UPDATE outbound_contacts SET state = 'failed' WHERE state = 'retry'")
    op.execute("UPDATE outbound_campaigns SET max_attempts = 1 WHERE max_attempts <> 1")
    op.create_table(
        "sandbox_destinations",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("organization_id", sa.Uuid(), sa.ForeignKey("organizations.id"), nullable=False),
        sa.Column("phone_e164", sa.String(16), nullable=False),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("verification", sa.String(12), nullable=False),
        sa.Column("verified_at", sa.DateTime(timezone=True)),
        sa.Column("consent_at", sa.DateTime(timezone=True)),
        sa.Column("do_not_call_at", sa.DateTime(timezone=True)),
        sa.Column("provider_rejected_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("organization_id", "phone_e164"),
        sa.CheckConstraint("verification IN ('unverified','manual','provider')", name="ck_sandbox_verification"),
    )
    op.create_table(
        "sandbox_campaigns",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("organization_id", sa.Uuid(), sa.ForeignKey("organizations.id"), nullable=False),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("agent_id", sa.Uuid(), nullable=False),
        sa.Column("state", sa.String(12), nullable=False),
        sa.Column("transport", sa.String(8), nullable=False),
        sa.Column("max_duration_seconds", sa.Integer(), nullable=False),
        sa.Column("max_calls", sa.SmallInteger(), nullable=False),
        sa.Column("max_usage_seconds", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("state IN ('draft','running','paused','stopped','completed')", name="ck_sandbox_campaign_state"),
        sa.CheckConstraint("transport IN ('teler','mock')", name="ck_sandbox_campaign_transport"),
        sa.ForeignKeyConstraint(["organization_id", "agent_id"], ["agents.organization_id", "agents.id"],
                                name="fk_sandbox_campaign_agent_same_org"),
    )
    op.create_table(
        "sandbox_campaign_targets",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("campaign_id", sa.Uuid(), sa.ForeignKey("sandbox_campaigns.id"), nullable=False),
        sa.Column("destination_id", sa.Uuid(), sa.ForeignKey("sandbox_destinations.id"), nullable=False),
        sa.Column("state", sa.String(12), nullable=False),
        sa.Column("active_slot", sa.SmallInteger(), nullable=False),
        sa.Column("attempt_count", sa.SmallInteger(), nullable=False),
        sa.Column("call_id", sa.Uuid(), sa.ForeignKey("calls.id")),
        sa.Column("provider_call_id", sa.String(64)),
        sa.Column("error", sa.String(240)),
        sa.Column("claimed_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("campaign_id", "destination_id"),
        sa.CheckConstraint("state IN ('queued','claimed','accepted','completed','failed','blocked','cancelled')",
                           name="ck_sandbox_target_state"),
    )
    op.create_index("ux_sandbox_active_target", "sandbox_campaign_targets", ["active_slot"], unique=True,
                    postgresql_where=sa.text("state IN ('claimed','accepted')"))
    op.create_index("ix_sandbox_destinations_organization_id", "sandbox_destinations", ["organization_id"])
    op.create_index("ix_sandbox_campaigns_organization_id", "sandbox_campaigns", ["organization_id"])


def downgrade():
    op.drop_table("sandbox_campaign_targets")
    op.drop_table("sandbox_campaigns")
    op.drop_table("sandbox_destinations")
