"""Phase 5A: organizations, users, sessions, invitations, password resets, usage metering and tenant scoping.

Every existing row is assigned to one default organization, so nothing is lost or orphaned. Tenant columns are
added nullable, back-filled, then made NOT NULL. Composite foreign keys (organization_id, parent_id) make the
database itself reject a row that points at another organization's agent, call, lead, source or integration.

Revision ID: 5a_tenancy
Revises: 4e_recording_unavailable
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "5a_tenancy"
down_revision = "4e_recording_unavailable"
branch_labels = None
depends_on = None

DEFAULT_ORG = "5a000000-0000-4000-8000-000000000001"
ALEX = "095ff21f-c5e2-4569-89a9-78bd8ba297b3"
UUID = postgresql.UUID(as_uuid=True)
TS = sa.DateTime(timezone=True)

# Tables that get an organization_id column (back-filled with the default organization).
TENANT_TABLES = ("agents", "calls", "recordings", "summary_jobs", "knowledge_sources", "agent_knowledge", "leads",
                 "lead_calls", "appointments", "pending_actions", "tool_executions", "integrations",
                 "integration_events", "deliveries")
# Parents referenced by (organization_id, id).
PARENTS = ("agents", "calls", "leads", "knowledge_sources", "integrations", "integration_events")
# (table, columns, parent, on delete)
COMPOSITE = (
    ("calls", "agent_id", "agents", "NO ACTION"),
    ("recordings", "call_id", "calls", "CASCADE"),
    ("usage_events", "call_id", "calls", "SET NULL (call_id)"),
    ("summary_jobs", "call_id", "calls", "CASCADE"),
    ("agent_knowledge", "agent_id", "agents", "CASCADE"),
    ("agent_knowledge", "source_id", "knowledge_sources", "CASCADE"),
    ("leads", "agent_id", "agents", "NO ACTION"),
    ("lead_calls", "lead_id", "leads", "CASCADE"),
    ("lead_calls", "call_id", "calls", "CASCADE"),
    ("appointments", "agent_id", "agents", "NO ACTION"),
    ("appointments", "call_id", "calls", "SET NULL (call_id)"),
    ("appointments", "lead_id", "leads", "SET NULL (lead_id)"),
    ("pending_actions", "call_id", "calls", "CASCADE"),
    ("pending_actions", "agent_id", "agents", "NO ACTION"),
    ("tool_executions", "call_id", "calls", "CASCADE"),
    ("deliveries", "integration_id", "integrations", "CASCADE"),
    ("deliveries", "event_id", "integration_events", "CASCADE"),
)


def upgrade() -> None:
    op.create_table(
        "organizations",
        sa.Column("id", UUID, primary_key=True),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("plan", sa.String(30), nullable=False, server_default="local"),
        sa.Column("max_concurrent_calls", sa.Integer()),
        sa.Column("billing_email", sa.String(254)),
        sa.Column("billing_customer_ref", sa.String(120)),
        sa.Column("created_at", TS, nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", TS, nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("max_concurrent_calls IS NULL OR max_concurrent_calls BETWEEN 1 AND 1000",
                           name="ck_organizations_limits"),
    )
    op.create_table(
        "users",
        sa.Column("id", UUID, primary_key=True),
        sa.Column("email", sa.String(254), nullable=False),
        sa.Column("name", sa.String(120), nullable=False, server_default=""),
        sa.Column("password_hash", sa.Text(), nullable=False),
        sa.Column("failed_logins", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("locked_until", TS),
        sa.Column("disabled_at", TS),
        sa.Column("last_organization_id", UUID, sa.ForeignKey("organizations.id", ondelete="SET NULL")),
        sa.Column("password_changed_at", TS, nullable=False, server_default=sa.func.now()),
        sa.Column("created_at", TS, nullable=False, server_default=sa.func.now()),
    )
    op.execute("CREATE UNIQUE INDEX ux_users_email ON users (lower(email))")
    op.create_table(
        "memberships",
        sa.Column("organization_id", UUID, sa.ForeignKey("organizations.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("user_id", UUID, sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True, index=True),
        sa.Column("role", sa.String(10), nullable=False),
        sa.Column("created_at", TS, nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("role IN ('member','admin','owner')", name="ck_memberships_role"),
    )
    op.create_table(
        "user_sessions",
        sa.Column("id", UUID, primary_key=True),
        sa.Column("token_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("user_id", UUID, sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True),
        sa.Column("organization_id", UUID, sa.ForeignKey("organizations.id", ondelete="SET NULL")),
        sa.Column("created_at", TS, nullable=False, server_default=sa.func.now()),
        sa.Column("last_seen_at", TS, nullable=False, server_default=sa.func.now()),
        sa.Column("expires_at", TS, nullable=False),
        sa.Column("revoked_at", TS),
        sa.Column("user_agent", sa.String(200), nullable=False, server_default=""),
    )
    op.create_table(
        "invitations",
        sa.Column("id", UUID, primary_key=True),
        sa.Column("organization_id", UUID, sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False,
                  index=True),
        sa.Column("email", sa.String(254), nullable=False),
        sa.Column("role", sa.String(10), nullable=False),
        sa.Column("token_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("invited_by", UUID, sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("created_at", TS, nullable=False, server_default=sa.func.now()),
        sa.Column("expires_at", TS, nullable=False),
        sa.Column("accepted_at", TS),
        sa.Column("revoked_at", TS),
        sa.CheckConstraint("role IN ('member','admin','owner')", name="ck_invitations_role"),
    )
    op.execute("CREATE UNIQUE INDEX ux_invitations_pending ON invitations (organization_id, lower(email)) "
               "WHERE accepted_at IS NULL AND revoked_at IS NULL")
    op.create_table(
        "password_resets",
        sa.Column("id", UUID, primary_key=True),
        sa.Column("user_id", UUID, sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True),
        sa.Column("token_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("created_at", TS, nullable=False, server_default=sa.func.now()),
        sa.Column("expires_at", TS, nullable=False),
        sa.Column("used_at", TS),
    )
    op.create_table(
        "usage_events",
        sa.Column("id", UUID, primary_key=True),
        sa.Column("organization_id", UUID, sa.ForeignKey("organizations.id"), nullable=False),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("quantity", sa.BigInteger(), nullable=False),
        sa.Column("call_id", UUID, sa.ForeignKey("calls.id", ondelete="SET NULL")),
        sa.Column("idempotency_key", sa.String(160), nullable=False, unique=True),
        sa.Column("occurred_at", TS, nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("kind IN ('call_seconds','recording_bytes','summary','tool_call') AND quantity >= 0",
                           name="ck_usage_events_kind"),
    )
    op.create_index("ix_usage_events_org_kind_time", "usage_events", ["organization_id", "kind", "occurred_at"])
    op.create_table(
        "audit_events",
        sa.Column("id", UUID, primary_key=True),
        sa.Column("organization_id", UUID, sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False),
        sa.Column("actor_id", UUID, sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("action", sa.String(60), nullable=False),
        sa.Column("target", sa.String(200), nullable=False, server_default=""),
        sa.Column("detail", postgresql.JSONB(), nullable=False, server_default="{}"),
        sa.Column("created_at", TS, nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_audit_events_org_time", "audit_events", ["organization_id", "created_at"])

    # The default organization takes the business name of the original default agent when there is one.
    op.execute(f"""
        INSERT INTO organizations (id, name)
        SELECT '{DEFAULT_ORG}', COALESCE(NULLIF((SELECT organization FROM agents WHERE id = '{ALEX}'), ''),
                                         'Default organization')
    """)
    for table in TENANT_TABLES:
        op.add_column(table, sa.Column("organization_id", UUID, nullable=True))
        op.execute(f"UPDATE {table} SET organization_id = '{DEFAULT_ORG}'")
        op.alter_column(table, "organization_id", nullable=False)
        op.create_foreign_key(f"fk_{table}_organization", table, "organizations", ["organization_id"], ["id"])
        op.create_index(f"ix_{table}_organization_id", table, ["organization_id"])
    for table in PARENTS:
        op.create_unique_constraint(f"uq_{table}_org_id", table, ["organization_id", "id"])
    for table, column, parent, on_delete in COMPOSITE:
        op.execute(f"ALTER TABLE {table} ADD CONSTRAINT fk_{table}_{column}_same_org FOREIGN KEY "
                   f"(organization_id, {column}) REFERENCES {parent} (organization_id, id) ON DELETE {on_delete}")
    # Dashboard idempotency keys are client supplied, so they are unique per organization, never globally.
    op.drop_constraint("appointments_idempotency_key_key", "appointments", type_="unique")
    op.create_unique_constraint("uq_appointments_org_idempotency", "appointments", ["organization_id", "idempotency_key"])


def downgrade() -> None:
    op.drop_constraint("uq_appointments_org_idempotency", "appointments", type_="unique")
    op.create_unique_constraint("appointments_idempotency_key_key", "appointments", ["idempotency_key"])
    for table, column, _, _ in COMPOSITE:
        op.drop_constraint(f"fk_{table}_{column}_same_org", table, type_="foreignkey")
    for table in PARENTS:
        op.drop_constraint(f"uq_{table}_org_id", table, type_="unique")
    for table in TENANT_TABLES:
        op.drop_index(f"ix_{table}_organization_id", table)
        op.drop_constraint(f"fk_{table}_organization", table, type_="foreignkey")
        op.drop_column(table, "organization_id")
    for table in ("audit_events", "usage_events", "password_resets", "invitations", "user_sessions", "memberships",
                  "users", "organizations"):
        op.drop_table(table)
