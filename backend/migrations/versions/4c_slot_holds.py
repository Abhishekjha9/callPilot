"""Database-enforced slot holds: live booking proposals for one agent can never overlap.

Lapsed holds are marked expired first, and any overlapping live holds that predate this constraint keep only the
most recent one (the others become superseded), so the constraint can be created on existing data.

Revision ID: 4c_slot_holds
Revises: 4b_integrations
"""
from alembic import op

revision = "4c_slot_holds"
down_revision = "4b_integrations"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("UPDATE pending_actions SET status = 'expired', resolved_at = now() "
               "WHERE status = 'pending' AND expires_at <= now()")
    op.execute("""
        UPDATE pending_actions older SET status = 'superseded', resolved_at = now()
        WHERE older.status = 'pending' AND EXISTS (
            SELECT 1 FROM pending_actions newer
            WHERE newer.status = 'pending' AND newer.agent_id = older.agent_id AND newer.id <> older.id
              AND tstzrange(newer.starts_at, newer.ends_at, '[)') && tstzrange(older.starts_at, older.ends_at, '[)')
              AND (newer.created_at, newer.id) > (older.created_at, older.id))
    """)
    op.execute("ALTER TABLE pending_actions ADD CONSTRAINT ex_pending_actions_no_overlap EXCLUDE USING gist "
               "(agent_id WITH =, tstzrange(starts_at, ends_at, '[)') WITH &&) WHERE (status = 'pending')")


def downgrade() -> None:
    op.execute("ALTER TABLE pending_actions DROP CONSTRAINT ex_pending_actions_no_overlap")
