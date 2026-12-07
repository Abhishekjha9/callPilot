"""Persist explicit recording decisions without rewriting historical consent."""
import sqlalchemy as sa
from alembic import op

revision = "31_recording_consent"
down_revision = "6b75f3bae562"


def upgrade():
    op.add_column("calls", sa.Column("recording_consent", sa.String(12), server_default="undecided", nullable=False))
    op.add_column("calls", sa.Column("recording_stopped_at", sa.DateTime(timezone=True)))
    op.execute("UPDATE calls SET recording_consent = 'granted' WHERE EXISTS "
               "(SELECT 1 FROM recordings WHERE recordings.call_id = calls.id)")
    op.create_check_constraint("ck_calls_recording_consent", "calls",
                               "recording_consent IN ('undecided', 'declined', 'granted')")


def downgrade():
    op.drop_constraint("ck_calls_recording_consent", "calls", type_="check")
    op.drop_column("calls", "recording_stopped_at")
    op.drop_column("calls", "recording_consent")
