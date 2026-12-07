"""Add tenant-owned mock telephone numbers and immutable simulation rates."""
import sqlalchemy as sa
from alembic import op

revision = "5c_mock_telephony"
down_revision = "5b_n8n_workflows"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "mock_numbers",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("organization_id", sa.Uuid(), sa.ForeignKey("organizations.id"), nullable=False),
        sa.Column("number", sa.String(12), nullable=False),
        sa.Column("agent_id", sa.Uuid(), nullable=False),
        sa.UniqueConstraint("organization_id", "number"),
        sa.ForeignKeyConstraint(["organization_id", "agent_id"], ["agents.organization_id", "agents.id"],
                                name="fk_mock_numbers_agent_same_org"),
    )
    op.create_index("ix_mock_numbers_organization_id", "mock_numbers", ["organization_id"])
    op.add_column("calls", sa.Column("mock_number", sa.String(12)))
    op.add_column("calls", sa.Column("mock_rate", sa.Numeric(8, 4)))


def downgrade():
    op.drop_column("calls", "mock_rate")
    op.drop_column("calls", "mock_number")
    op.drop_table("mock_numbers")
