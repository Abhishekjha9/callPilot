"""Editable knowledge metadata and full source text."""
import sqlalchemy as sa
from alembic import op

revision = "5f_knowledge_editor"
down_revision = "5e_sandbox_campaigns"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("knowledge_sources", sa.Column("category", sa.String(80), nullable=False, server_default="General"))
    op.add_column("knowledge_sources", sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()))
    op.add_column("knowledge_sources", sa.Column("body", sa.Text(), nullable=False, server_default=""))
    op.execute("""UPDATE knowledge_sources AS s SET body = COALESCE((
        SELECT string_agg(c.content, E'\n\n' ORDER BY c.position)
        FROM knowledge_chunks AS c WHERE c.source_id=s.id AND c.revision=s.revision
    ), '')""")


def downgrade():
    op.drop_column("knowledge_sources", "body")
    op.drop_column("knowledge_sources", "enabled")
    op.drop_column("knowledge_sources", "category")
