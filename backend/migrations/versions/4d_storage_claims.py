"""Storage claims: the database half of a two-sided ownership claim on the recordings directory. Additive only.

Revision ID: 4d_storage_claims
Revises: 4c_slot_holds
"""
import sqlalchemy as sa
from alembic import op

revision = "4d_storage_claims"
down_revision = "4c_slot_holds"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "storage_claims",
        sa.Column("kind", sa.String(length=40), nullable=False),
        sa.Column("root", sa.Text(), nullable=False),
        sa.Column("token", sa.String(length=64), nullable=False),
        sa.Column("database_identity", sa.String(length=200), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("kind"),
    )


def downgrade() -> None:
    op.drop_table("storage_claims")
