"""Recordings whose file is permanently lost: an 'unavailable' status plus reason and time. Additive only.

Revision ID: 4e_recording_unavailable
Revises: 4d_storage_claims
"""
import sqlalchemy as sa
from alembic import op

revision = "4e_recording_unavailable"
down_revision = "4d_storage_claims"
branch_labels = None
depends_on = None

OLD = "'pending','ready','failed','incomplete','deleted'"
NEW = OLD + ",'unavailable'"


def upgrade() -> None:
    op.add_column("recordings", sa.Column("unavailable_reason", sa.Text(), nullable=True))
    op.add_column("recordings", sa.Column("unavailable_at", sa.DateTime(timezone=True), nullable=True))
    op.drop_constraint("recordings_status_check", "recordings", type_="check")
    op.create_check_constraint("recordings_status_check", "recordings", f"status IN ({NEW})")
    op.drop_constraint("calls_recording_status_check", "calls", type_="check")
    op.create_check_constraint("calls_recording_status_check", "calls", f"recording_status IN ('disabled',{NEW})")


def downgrade() -> None:
    op.drop_constraint("calls_recording_status_check", "calls", type_="check")
    op.create_check_constraint("calls_recording_status_check", "calls", f"recording_status IN ('disabled',{OLD})")
    op.drop_constraint("recordings_status_check", "recordings", type_="check")
    op.create_check_constraint("recordings_status_check", "recordings", f"status IN ({OLD})")
    op.drop_column("recordings", "unavailable_at")
    op.drop_column("recordings", "unavailable_reason")
