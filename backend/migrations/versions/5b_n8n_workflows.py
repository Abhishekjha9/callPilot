"""Add managed n8n workflow configuration and durable execution receipts."""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "5b_n8n_workflows"
down_revision = "5a_tenancy"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("integrations", sa.Column("workflow_template", sa.String(40), nullable=True))
    op.add_column("deliveries", sa.Column("workflow_receipt", JSONB, nullable=True))


def downgrade():
    op.drop_column("deliveries", "workflow_receipt")
    op.drop_column("integrations", "workflow_template")
