from datetime import date, datetime, time
from decimal import Decimal
from uuid import UUID, uuid4

from sqlalchemy import func, text as text_sql
from sqlalchemy import BigInteger, Boolean, CheckConstraint, Computed, Date, DateTime, ForeignKey, ForeignKeyConstraint, Index, Integer, Numeric, SmallInteger, String, Text, Time, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB, TSVECTOR
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from .database import now


def text_lower(column):
    return func.lower(text_sql(column))

ALEX_ID = UUID("095ff21f-c5e2-4569-89a9-78bd8ba297b3")
# Every row that existed before multi-tenancy was moved into this organization by migration 5a.
DEFAULT_ORG_ID = UUID("5a000000-0000-4000-8000-000000000001")
ROLES = ("member", "admin", "owner")


class Base(DeclarativeBase):
    type_annotation_map = {datetime: DateTime(timezone=True)}


def tenant():
    """The owning organization. Always set by the server from the authenticated session or the parent row."""
    return mapped_column(ForeignKey("organizations.id"), index=True)


class Organization(Base):
    __tablename__ = "organizations"
    __table_args__ = (CheckConstraint("max_concurrent_calls IS NULL OR max_concurrent_calls BETWEEN 1 AND 1000",
                                      name="ck_organizations_limits"),)
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    name: Mapped[str] = mapped_column(String(120))
    # Billing foundations (no payment provider yet): plan name, optional per-tenant call limit, billing contact.
    plan: Mapped[str] = mapped_column(String(30), default="local", server_default="local")
    max_concurrent_calls: Mapped[int | None]
    billing_email: Mapped[str | None] = mapped_column(String(254))
    billing_customer_ref: Mapped[str | None] = mapped_column(String(120))
    created_at: Mapped[datetime] = mapped_column(default=now)
    updated_at: Mapped[datetime] = mapped_column(default=now, onupdate=now)


class User(Base):
    __tablename__ = "users"
    __table_args__ = (Index("ux_users_email", text_lower("email"), unique=True),)
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    email: Mapped[str] = mapped_column(String(254))
    name: Mapped[str] = mapped_column(String(120), default="")
    password_hash: Mapped[str] = mapped_column(Text)
    failed_logins: Mapped[int] = mapped_column(default=0, server_default="0")
    locked_until: Mapped[datetime | None]
    disabled_at: Mapped[datetime | None]
    last_organization_id: Mapped[UUID | None] = mapped_column(ForeignKey("organizations.id", ondelete="SET NULL"))
    password_changed_at: Mapped[datetime] = mapped_column(default=now)
    created_at: Mapped[datetime] = mapped_column(default=now)


class Membership(Base):
    __tablename__ = "memberships"
    __table_args__ = (CheckConstraint("role IN ('member','admin','owner')", name="ck_memberships_role"),)
    organization_id: Mapped[UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"), primary_key=True)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True, index=True)
    role: Mapped[str] = mapped_column(String(10))
    created_at: Mapped[datetime] = mapped_column(default=now)


class UserSession(Base):
    """A signed-in browser. The cookie holds a random token; only its SHA-256 digest is stored."""
    __tablename__ = "user_sessions"
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    organization_id: Mapped[UUID | None] = mapped_column(ForeignKey("organizations.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(default=now)
    last_seen_at: Mapped[datetime] = mapped_column(default=now)
    expires_at: Mapped[datetime]
    revoked_at: Mapped[datetime | None]
    user_agent: Mapped[str] = mapped_column(String(200), default="")


class Invitation(Base):
    __tablename__ = "invitations"
    __table_args__ = (
        CheckConstraint("role IN ('member','admin','owner')", name="ck_invitations_role"),
        Index("ux_invitations_pending", "organization_id", text_lower("email"), unique=True,
              postgresql_where=text_sql("accepted_at IS NULL AND revoked_at IS NULL")),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    organization_id: Mapped[UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"), index=True)
    email: Mapped[str] = mapped_column(String(254))
    role: Mapped[str] = mapped_column(String(10))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    invited_by: Mapped[UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(default=now)
    expires_at: Mapped[datetime]
    accepted_at: Mapped[datetime | None]
    revoked_at: Mapped[datetime | None]


class PasswordReset(Base):
    __tablename__ = "password_resets"
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    created_at: Mapped[datetime] = mapped_column(default=now)
    expires_at: Mapped[datetime]
    used_at: Mapped[datetime | None]


USAGE_KINDS = ("call_seconds", "recording_bytes", "summary", "tool_call")


class UsageEvent(Base):
    """Append-only metering record. idempotency_key makes every source event count exactly once."""
    __tablename__ = "usage_events"
    __table_args__ = (
        CheckConstraint("kind IN ('call_seconds','recording_bytes','summary','tool_call') AND quantity >= 0",
                        name="ck_usage_events_kind"),
        Index("ix_usage_events_org_kind_time", "organization_id", "kind", "occurred_at"),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    organization_id: Mapped[UUID] = mapped_column(ForeignKey("organizations.id"))
    kind: Mapped[str] = mapped_column(String(20))
    quantity: Mapped[int] = mapped_column(BigInteger)
    call_id: Mapped[UUID | None] = mapped_column(ForeignKey("calls.id", ondelete="SET NULL"))
    idempotency_key: Mapped[str] = mapped_column(String(160), unique=True)
    occurred_at: Mapped[datetime] = mapped_column(default=now)


class AuditEvent(Base):
    __tablename__ = "audit_events"
    __table_args__ = (Index("ix_audit_events_org_time", "organization_id", "created_at"),)
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    organization_id: Mapped[UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"))
    actor_id: Mapped[UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    action: Mapped[str] = mapped_column(String(60))
    target: Mapped[str] = mapped_column(String(200), default="")
    detail: Mapped[dict] = mapped_column(JSONB, default=dict)
    created_at: Mapped[datetime] = mapped_column(default=now)


class Agent(Base):
    __tablename__ = "agents"
    __table_args__ = (CheckConstraint("max_duration_seconds BETWEEN 30 AND 7200 AND language = 'en'",
                                      name="ck_agents_voice_limits"),)
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    organization_id: Mapped[UUID] = tenant()
    name: Mapped[str] = mapped_column(String(80))
    description: Mapped[str] = mapped_column(Text)
    organization: Mapped[str] = mapped_column(String(120), server_default="")
    system_prompt: Mapped[str] = mapped_column(Text, server_default="")
    greeting: Mapped[str] = mapped_column(Text, server_default="")
    language: Mapped[str] = mapped_column(String(8), server_default="en")
    voice: Mapped[str] = mapped_column(String(100), server_default="en_US-lessac-medium")
    objectives: Mapped[str] = mapped_column(Text, server_default="")
    tone: Mapped[str] = mapped_column(String(120), server_default="")
    max_duration_seconds: Mapped[int] = mapped_column(server_default="900")
    active: Mapped[bool] = mapped_column(server_default="true")
    archived_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(default=now)
    updated_at: Mapped[datetime] = mapped_column(default=now, onupdate=now)


class MockNumber(Base):
    __tablename__ = "mock_numbers"
    __table_args__ = (
        UniqueConstraint("organization_id", "number"),
        ForeignKeyConstraint(["organization_id", "agent_id"], ["agents.organization_id", "agents.id"],
                             name="fk_mock_numbers_agent_same_org"),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    organization_id: Mapped[UUID] = tenant()
    number: Mapped[str] = mapped_column(String(12))
    agent_id: Mapped[UUID]


class Call(Base):
    __tablename__ = "calls"
    __table_args__ = (
        CheckConstraint("status IN ('connecting','active','completed','failed','interrupted')"),
        CheckConstraint("recording_status IN ('disabled','pending','ready','failed','incomplete','deleted','unavailable')"),
        CheckConstraint("duration_seconds >= 0"),
        CheckConstraint("recording_consent IN ('undecided', 'declined', 'granted')", name="ck_calls_recording_consent"),
        Index("ix_calls_status_created", "status", "created_at"),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    organization_id: Mapped[UUID] = tenant()
    agent_id: Mapped[UUID] = mapped_column(ForeignKey("agents.id"), index=True)
    mock_outbound: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    mock_number: Mapped[str | None] = mapped_column(String(12))
    mock_rate: Mapped[Decimal | None] = mapped_column(Numeric(8, 4))
    agent_snapshot: Mapped[dict | None] = mapped_column(JSONB)
    livekit_room_name: Mapped[str] = mapped_column(String(100), unique=True)
    participant_identity: Mapped[str] = mapped_column(String(100), unique=True)
    started_at: Mapped[datetime | None]
    ended_at: Mapped[datetime | None]
    duration_seconds: Mapped[int] = mapped_column(default=0)
    status: Mapped[str] = mapped_column(String(20), default="connecting")
    disconnect_reason: Mapped[str | None] = mapped_column(String(80))
    last_seen_at: Mapped[datetime | None]
    recording_status: Mapped[str] = mapped_column(String(20), default="disabled")
    recording_consent: Mapped[str] = mapped_column(String(12), server_default="undecided")
    recording_stopped_at: Mapped[datetime | None]
    recording_token_hash: Mapped[str | None] = mapped_column(String(64))
    tool_token_hash: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(default=now, index=True)


class OutboundCampaign(Base):
    __tablename__ = "outbound_campaigns"
    __table_args__ = (
        CheckConstraint("state IN ('draft','running','paused','stopped','completed')", name="ck_outbound_campaign_state"),
        CheckConstraint("mode IN ('scripted','voice') AND max_attempts BETWEEN 1 AND 4", name="ck_outbound_campaign_settings"),
        ForeignKeyConstraint(["organization_id", "agent_id"], ["agents.organization_id", "agents.id"],
                             name="fk_outbound_campaign_agent_same_org"),
    )
    organization_id: Mapped[UUID] = mapped_column(ForeignKey("organizations.id"), primary_key=True)
    agent_id: Mapped[UUID | None]
    state: Mapped[str] = mapped_column(String(12), default="draft")
    mode: Mapped[str] = mapped_column(String(10), default="scripted")
    max_attempts: Mapped[int] = mapped_column(SmallInteger, default=1)


class OutboundContact(Base):
    __tablename__ = "outbound_contacts"
    __table_args__ = (
        UniqueConstraint("organization_id", "extension"),
        Index("ix_outbound_contact_queue", "organization_id", "state", "available_at", "created_at"),
        Index("ux_outbound_contact_active", "organization_id", unique=True,
              postgresql_where=text_sql("state IN ('waiting','in_progress')")),
        CheckConstraint("extension ~ '^[0-9]{4}$' AND scenario IN ('answer','no_answer','retry_once')",
                        name="ck_outbound_contact_simulation"),
        CheckConstraint("state IN ('queued','retry','waiting','in_progress','completed','failed','cancelled') "
                        "AND attempts BETWEEN 0 AND 4", name="ck_outbound_contact_state"),
        ForeignKeyConstraint(["organization_id", "call_id"], ["calls.organization_id", "calls.id"],
                             name="fk_outbound_contact_call_same_org"),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    organization_id: Mapped[UUID] = mapped_column(ForeignKey("outbound_campaigns.organization_id"))
    extension: Mapped[str] = mapped_column(String(4))
    name: Mapped[str] = mapped_column(String(100), default="")
    scenario: Mapped[str] = mapped_column(String(12))
    state: Mapped[str] = mapped_column(String(12), default="queued")
    attempts: Mapped[int] = mapped_column(SmallInteger, default=0)
    call_id: Mapped[UUID | None]
    available_at: Mapped[datetime] = mapped_column(default=now)
    created_at: Mapped[datetime] = mapped_column(default=now)
    removed_at: Mapped[datetime | None]


class SandboxDestination(Base):
    """A real destination; verification is an administrator's console observation."""
    __tablename__ = "sandbox_destinations"
    __table_args__ = (
        UniqueConstraint("organization_id", "phone_e164"),
        CheckConstraint("verification IN ('unverified','manual','provider')", name="ck_sandbox_verification"),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    organization_id: Mapped[UUID] = tenant()
    phone_e164: Mapped[str] = mapped_column(String(16))
    name: Mapped[str] = mapped_column(String(100), default="")
    verification: Mapped[str] = mapped_column(String(12), default="unverified")
    verified_at: Mapped[datetime | None]
    consent_at: Mapped[datetime | None]
    do_not_call_at: Mapped[datetime | None]
    provider_rejected_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(default=now)


class SandboxCampaign(Base):
    __tablename__ = "sandbox_campaigns"
    __table_args__ = (
        CheckConstraint("state IN ('draft','running','paused','stopped','completed')", name="ck_sandbox_campaign_state"),
        CheckConstraint("transport IN ('teler','mock')", name="ck_sandbox_campaign_transport"),
        ForeignKeyConstraint(["organization_id", "agent_id"], ["agents.organization_id", "agents.id"],
                             name="fk_sandbox_campaign_agent_same_org"),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    organization_id: Mapped[UUID] = tenant()
    name: Mapped[str] = mapped_column(String(100))
    agent_id: Mapped[UUID]
    state: Mapped[str] = mapped_column(String(12), default="draft")
    transport: Mapped[str] = mapped_column(String(8), default="teler")
    max_duration_seconds: Mapped[int] = mapped_column(Integer, default=120)
    max_calls: Mapped[int] = mapped_column(SmallInteger, default=5)
    max_usage_seconds: Mapped[int] = mapped_column(Integer, default=600)
    created_at: Mapped[datetime] = mapped_column(default=now)


class SandboxCampaignTarget(Base):
    __tablename__ = "sandbox_campaign_targets"
    __table_args__ = (
        UniqueConstraint("campaign_id", "destination_id"),
        Index("ux_sandbox_active_target", "active_slot", unique=True,
              postgresql_where=text_sql("state IN ('claimed','accepted')")),
        CheckConstraint("state IN ('queued','claimed','accepted','completed','failed','blocked','cancelled')",
                        name="ck_sandbox_target_state"),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    campaign_id: Mapped[UUID] = mapped_column(ForeignKey("sandbox_campaigns.id"))
    destination_id: Mapped[UUID] = mapped_column(ForeignKey("sandbox_destinations.id"))
    state: Mapped[str] = mapped_column(String(12), default="queued")
    active_slot: Mapped[int] = mapped_column(SmallInteger, default=1)
    attempt_count: Mapped[int] = mapped_column(SmallInteger, default=0)
    call_id: Mapped[UUID | None] = mapped_column(ForeignKey("calls.id"))
    provider_call_id: Mapped[str | None] = mapped_column(String(64))
    error: Mapped[str | None] = mapped_column(String(240))
    claimed_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(default=now)


class Transcript(Base):
    __tablename__ = "transcripts"
    __table_args__ = (
        UniqueConstraint("call_id", "sequence_number"),
        UniqueConstraint("call_id", "event_id"),
        CheckConstraint("speaker IN ('caller','agent') AND sequence_number > 0"),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    call_id: Mapped[UUID] = mapped_column(ForeignKey("calls.id", ondelete="CASCADE"))
    event_id: Mapped[str] = mapped_column(String(120))
    speaker: Mapped[str] = mapped_column(String(10))
    content: Mapped[str] = mapped_column(Text)
    timestamp: Mapped[datetime]
    sequence_number: Mapped[int]
    is_final: Mapped[bool] = mapped_column(Boolean, default=True)


class Recording(Base):
    __tablename__ = "recordings"
    __table_args__ = (
        CheckConstraint("status IN ('pending','ready','failed','incomplete','deleted','unavailable')"),
        CheckConstraint("consent_status = 'granted' AND size_bytes >= 0 AND duration_seconds >= 0"),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    organization_id: Mapped[UUID] = tenant()
    call_id: Mapped[UUID] = mapped_column(ForeignKey("calls.id", ondelete="CASCADE"), unique=True)
    storage_path: Mapped[str | None] = mapped_column(String(100), unique=True)
    mime_type: Mapped[str | None] = mapped_column(String(45))
    duration_seconds: Mapped[int] = mapped_column(default=0)
    size_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    status: Mapped[str] = mapped_column(String(20), default="pending")
    consent_status: Mapped[str] = mapped_column(String(10), default="granted")
    created_at: Mapped[datetime] = mapped_column(default=now, index=True)
    # "unavailable": the audio file is permanently lost but the row is kept (transcripts, summary and analytics stay).
    unavailable_reason: Mapped[str | None] = mapped_column(Text)
    unavailable_at: Mapped[datetime | None]


class Summary(Base):
    __tablename__ = "summaries"
    __table_args__ = (CheckConstraint("outcome IN ('interested','not_interested','follow_up','information_requested','unresolved','unknown')"),)
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    call_id: Mapped[UUID] = mapped_column(ForeignKey("calls.id", ondelete="CASCADE"), unique=True)
    summary: Mapped[str] = mapped_column(Text)
    outcome: Mapped[str] = mapped_column(String(30))
    customer_requirements: Mapped[list[str]] = mapped_column(JSONB)
    key_points: Mapped[list[str]] = mapped_column(JSONB)
    follow_up_required: Mapped[bool]
    generated_at: Mapped[datetime] = mapped_column(default=now)


class SummaryJob(Base):
    __tablename__ = "summary_jobs"
    __table_args__ = (
        CheckConstraint("status IN ('queued','running','ready','failed') AND attempts >= 0"),
        Index("ix_summary_jobs_status_ready", "status", "available_at"),
    )
    call_id: Mapped[UUID] = mapped_column(ForeignKey("calls.id", ondelete="CASCADE"), primary_key=True)
    organization_id: Mapped[UUID] = tenant()
    status: Mapped[str] = mapped_column(String(10), default="queued")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    available_at: Mapped[datetime] = mapped_column(default=now)
    lease_id: Mapped[UUID | None]
    error: Mapped[str | None] = mapped_column(Text)



class KnowledgeSource(Base):
    __tablename__ = "knowledge_sources"
    __table_args__ = (CheckConstraint("kind IN ('txt','md','pdf','faq')"),)
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    organization_id: Mapped[UUID] = tenant()
    name: Mapped[str] = mapped_column(String(150))
    category: Mapped[str] = mapped_column(String(80), default="General", server_default="General")
    enabled: Mapped[bool] = mapped_column(default=True, server_default="true")
    body: Mapped[str] = mapped_column(Text, default="", server_default="")
    filename: Mapped[str] = mapped_column(String(180))
    kind: Mapped[str] = mapped_column(String(8))
    size_bytes: Mapped[int]
    revision: Mapped[int] = mapped_column(default=1)
    created_at: Mapped[datetime] = mapped_column(default=now)
    updated_at: Mapped[datetime] = mapped_column(default=now, onupdate=now)


class KnowledgeChunk(Base):
    __tablename__ = "knowledge_chunks"
    __table_args__ = (
        UniqueConstraint("source_id", "revision", "position"),
        Index("ix_knowledge_fts", "search_vector", postgresql_using="gin"),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    source_id: Mapped[UUID] = mapped_column(ForeignKey("knowledge_sources.id", ondelete="CASCADE"))
    revision: Mapped[int]
    position: Mapped[int]
    content: Mapped[str] = mapped_column(Text)
    search_vector: Mapped[str] = mapped_column(
        TSVECTOR, Computed("to_tsvector('english'::regconfig, content)", persisted=True)
    )


class AgentKnowledge(Base):
    __tablename__ = "agent_knowledge"
    organization_id: Mapped[UUID] = tenant()
    agent_id: Mapped[UUID] = mapped_column(ForeignKey("agents.id", ondelete="CASCADE"), primary_key=True)
    source_id: Mapped[UUID] = mapped_column(ForeignKey("knowledge_sources.id", ondelete="CASCADE"), primary_key=True,
                                          index=True)


LEAD_STATUSES = ("new", "qualified", "interested", "follow_up", "converted", "not_interested")


class Lead(Base):
    __tablename__ = "leads"
    __table_args__ = (CheckConstraint("status IN ('new','qualified','interested','follow_up','converted','not_interested')"),
                      Index("ix_leads_status_created", "status", "created_at"))
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    organization_id: Mapped[UUID] = tenant()
    agent_id: Mapped[UUID] = mapped_column(ForeignKey("agents.id"), index=True)
    name: Mapped[str | None] = mapped_column(String(120))
    email: Mapped[str | None] = mapped_column(String(254))
    phone: Mapped[str | None] = mapped_column(String(60))
    company: Mapped[str | None] = mapped_column(String(140))
    service: Mapped[str | None] = mapped_column(String(240))
    requirements: Mapped[str | None] = mapped_column(Text)
    budget: Mapped[str | None] = mapped_column(String(160))
    timeline: Mapped[str | None] = mapped_column(String(160))
    status: Mapped[str] = mapped_column(String(20), default="new")
    follow_up_required: Mapped[bool] = mapped_column(default=False)
    summary: Mapped[str] = mapped_column(Text, default="")
    notes: Mapped[str] = mapped_column(Text, default="")
    manually_edited: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = mapped_column(default=now)
    updated_at: Mapped[datetime] = mapped_column(default=now, onupdate=now)


class LeadCall(Base):
    __tablename__ = "lead_calls"
    organization_id: Mapped[UUID] = tenant()
    call_id: Mapped[UUID] = mapped_column(ForeignKey("calls.id", ondelete="CASCADE"), primary_key=True)
    lead_id: Mapped[UUID] = mapped_column(ForeignKey("leads.id", ondelete="CASCADE"), index=True)


TOOL_NAMES = ("check_availability", "propose_appointment", "confirm_appointment", "capture_lead")


class AgentTool(Base):
    """An enabled tool for an agent. A missing row means the tool is disabled."""
    __tablename__ = "agent_tools"
    __table_args__ = (CheckConstraint(
        "tool IN ('check_availability','propose_appointment','confirm_appointment','capture_lead')",
        name="ck_agent_tools_tool"),)
    agent_id: Mapped[UUID] = mapped_column(ForeignKey("agents.id", ondelete="CASCADE"), primary_key=True)
    tool: Mapped[str] = mapped_column(String(40), primary_key=True)


class SchedulingSettings(Base):
    __tablename__ = "scheduling_settings"
    __table_args__ = (CheckConstraint(
        "duration_minutes BETWEEN 5 AND 480 AND min_notice_minutes BETWEEN 0 AND 10080 "
        "AND horizon_days BETWEEN 1 AND 365 AND pending_ttl_seconds BETWEEN 30 AND 900",
        name="ck_scheduling_settings_limits"),)
    agent_id: Mapped[UUID] = mapped_column(ForeignKey("agents.id", ondelete="CASCADE"), primary_key=True)
    timezone: Mapped[str] = mapped_column(String(64), default="UTC")
    duration_minutes: Mapped[int] = mapped_column(default=30)
    min_notice_minutes: Mapped[int] = mapped_column(default=60)
    horizon_days: Mapped[int] = mapped_column(default=30)
    pending_ttl_seconds: Mapped[int] = mapped_column(default=120)
    updated_at: Mapped[datetime] = mapped_column(default=now, onupdate=now)


class AvailabilityRule(Base):
    """Weekly working hours in the business time zone (weekday 0 is Monday)."""
    __tablename__ = "availability_rules"
    __table_args__ = (CheckConstraint("weekday BETWEEN 0 AND 6 AND start_time < end_time",
                                      name="ck_availability_rules_window"),)
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    agent_id: Mapped[UUID] = mapped_column(ForeignKey("agents.id", ondelete="CASCADE"), index=True)
    weekday: Mapped[int] = mapped_column(SmallInteger)
    start_time: Mapped[time] = mapped_column(Time)
    end_time: Mapped[time] = mapped_column(Time)


class AvailabilityException(Base):
    """A date-specific change: closed all day, a closed window, or extra open hours."""
    __tablename__ = "availability_exceptions"
    __table_args__ = (CheckConstraint(
        "(kind = 'closed' AND start_time IS NULL AND end_time IS NULL) "
        "OR (kind IN ('closed','open') AND start_time IS NOT NULL AND end_time IS NOT NULL AND start_time < end_time)",
        name="ck_availability_exceptions_window"),)
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    agent_id: Mapped[UUID] = mapped_column(ForeignKey("agents.id", ondelete="CASCADE"), index=True)
    day: Mapped[date] = mapped_column(Date)
    kind: Mapped[str] = mapped_column(String(8))
    start_time: Mapped[time | None] = mapped_column(Time)
    end_time: Mapped[time | None] = mapped_column(Time)
    note: Mapped[str] = mapped_column(String(200), default="")


APPOINTMENT_STATUSES = ("confirmed", "cancelled", "rescheduled")


class Appointment(Base):
    """A booked appointment. Overlapping confirmed appointments per agent are rejected by an exclusion constraint."""
    __tablename__ = "appointments"
    __table_args__ = (
        CheckConstraint("ends_at > starts_at AND status IN ('confirmed','cancelled','rescheduled') "
                        "AND source IN ('voice','dashboard')", name="ck_appointments_valid"),
        Index("ix_appointments_agent_start", "agent_id", "starts_at"),
        UniqueConstraint("organization_id", "idempotency_key", name="uq_appointments_org_idempotency"),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    organization_id: Mapped[UUID] = tenant()
    agent_id: Mapped[UUID] = mapped_column(ForeignKey("agents.id"))
    call_id: Mapped[UUID | None] = mapped_column(ForeignKey("calls.id", ondelete="SET NULL"), index=True)
    lead_id: Mapped[UUID | None] = mapped_column(ForeignKey("leads.id", ondelete="SET NULL"), index=True)
    rescheduled_from_id: Mapped[UUID | None] = mapped_column(ForeignKey("appointments.id"), unique=True)
    starts_at: Mapped[datetime]
    ends_at: Mapped[datetime]
    timezone: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(12), default="confirmed")
    source: Mapped[str] = mapped_column(String(10), default="voice")
    caller_name: Mapped[str | None] = mapped_column(String(120))
    caller_phone: Mapped[str | None] = mapped_column(String(60))
    caller_email: Mapped[str | None] = mapped_column(String(254))
    notes: Mapped[str] = mapped_column(Text, default="")
    idempotency_key: Mapped[str] = mapped_column(String(120))  # unique per organization (uq_appointments_org_idempotency)
    cancelled_at: Mapped[datetime | None]
    cancel_reason: Mapped[str | None] = mapped_column(String(300))
    created_at: Mapped[datetime] = mapped_column(default=now)
    updated_at: Mapped[datetime] = mapped_column(default=now, onupdate=now)


class AppointmentEvent(Base):
    """Append-only booking history."""
    __tablename__ = "appointment_events"
    __table_args__ = (CheckConstraint("kind IN ('booked','cancelled','rescheduled')", name="ck_appointment_events_kind"),)
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    appointment_id: Mapped[UUID] = mapped_column(ForeignKey("appointments.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(12))
    actor: Mapped[str] = mapped_column(String(12))
    detail: Mapped[dict] = mapped_column(JSONB, default=dict)
    created_at: Mapped[datetime] = mapped_column(default=now)


PENDING_STATUSES = ("pending", "confirmed", "declined", "expired", "superseded", "failed")


class PendingAction(Base):
    """A consequential action proposed during a call that needs the caller's explicit confirmation."""
    __tablename__ = "pending_actions"
    __table_args__ = (
        CheckConstraint("status IN ('pending','confirmed','declined','expired','superseded','failed') "
                        "AND action = 'book_appointment' AND ends_at > starts_at AND ambiguous_replies >= 0",
                        name="ck_pending_actions_valid"),
        UniqueConstraint("call_id", "idempotency_key"),
        Index("ix_pending_actions_hold", "agent_id", "status", "expires_at"),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    organization_id: Mapped[UUID] = tenant()
    call_id: Mapped[UUID] = mapped_column(ForeignKey("calls.id", ondelete="CASCADE"))
    agent_id: Mapped[UUID] = mapped_column(ForeignKey("agents.id"))
    action: Mapped[str] = mapped_column(String(30), default="book_appointment")
    idempotency_key: Mapped[str] = mapped_column(String(120))
    payload: Mapped[dict] = mapped_column(JSONB)
    summary: Mapped[str] = mapped_column(Text)
    starts_at: Mapped[datetime]
    ends_at: Mapped[datetime]
    status: Mapped[str] = mapped_column(String(12), default="pending")
    ambiguous_replies: Mapped[int] = mapped_column(default=0)
    expires_at: Mapped[datetime]
    presented_at: Mapped[datetime | None]
    resolved_at: Mapped[datetime | None]
    appointment_id: Mapped[UUID | None] = mapped_column(ForeignKey("appointments.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(default=now)


class ToolExecution(Base):
    """Append-only audit log of every tool request made during a call."""
    __tablename__ = "tool_executions"
    __table_args__ = (
        CheckConstraint("status IN ('succeeded','rejected','failed')", name="ck_tool_executions_status"),
        UniqueConstraint("call_id", "tool", "idempotency_key"),
        Index("ix_tool_executions_call_created", "call_id", "created_at"),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    organization_id: Mapped[UUID] = tenant()
    call_id: Mapped[UUID] = mapped_column(ForeignKey("calls.id", ondelete="CASCADE"))
    agent_id: Mapped[UUID] = mapped_column(ForeignKey("agents.id"))
    tool: Mapped[str] = mapped_column(String(40))
    idempotency_key: Mapped[str] = mapped_column(String(120))
    status: Mapped[str] = mapped_column(String(10))
    http_status: Mapped[int] = mapped_column(SmallInteger)
    error_code: Mapped[str | None] = mapped_column(String(40))
    request: Mapped[dict] = mapped_column(JSONB, default=dict)
    response: Mapped[dict] = mapped_column(JSONB, default=dict)
    duration_ms: Mapped[int] = mapped_column(default=0)
    created_at: Mapped[datetime] = mapped_column(default=now)


class Integration(Base):
    """An outbound webhook or n8n endpoint. Its secrets live in the credential store, never in this table."""
    __tablename__ = "integrations"
    __table_args__ = (CheckConstraint("kind IN ('webhook','n8n')", name="ck_integrations_kind"),)
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    organization_id: Mapped[UUID] = tenant()
    name: Mapped[str] = mapped_column(String(80))
    kind: Mapped[str] = mapped_column(String(10), default="webhook")
    workflow_template: Mapped[str | None] = mapped_column(String(40))
    url: Mapped[str] = mapped_column(String(500))
    events: Mapped[list[str]] = mapped_column(JSONB)
    active: Mapped[bool] = mapped_column(default=True)
    inbound_enabled: Mapped[bool] = mapped_column(default=False)
    auth_header: Mapped[str | None] = mapped_column(String(60))
    created_at: Mapped[datetime] = mapped_column(default=now)
    updated_at: Mapped[datetime] = mapped_column(default=now, onupdate=now)


class IntegrationEvent(Base):
    """Transactional outbox: written in the same transaction as the change it describes."""
    __tablename__ = "integration_events"
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    organization_id: Mapped[UUID] = tenant()
    kind: Mapped[str] = mapped_column(String(60))
    payload: Mapped[dict] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(default=now, index=True)


class Delivery(Base):
    __tablename__ = "deliveries"
    __table_args__ = (
        CheckConstraint("status IN ('pending','delivering','succeeded','dead') AND attempts >= 0",
                        name="ck_deliveries_status"),
        UniqueConstraint("event_id", "integration_id"),
        Index("ix_deliveries_due", "status", "next_attempt_at"),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    organization_id: Mapped[UUID] = tenant()
    event_id: Mapped[UUID] = mapped_column(ForeignKey("integration_events.id", ondelete="CASCADE"))
    integration_id: Mapped[UUID] = mapped_column(ForeignKey("integrations.id", ondelete="CASCADE"), index=True)
    status: Mapped[str] = mapped_column(String(12), default="pending")
    attempts: Mapped[int] = mapped_column(default=0)
    next_attempt_at: Mapped[datetime] = mapped_column(default=now)
    lease_id: Mapped[UUID | None]
    workflow_receipt: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    last_status_code: Mapped[int | None] = mapped_column(SmallInteger)
    last_error: Mapped[str | None] = mapped_column(String(300))
    created_at: Mapped[datetime] = mapped_column(default=now)
    delivered_at: Mapped[datetime | None]


class DeliveryAttempt(Base):
    __tablename__ = "delivery_attempts"
    __table_args__ = (CheckConstraint("outcome IN ('succeeded','retry','dead')", name="ck_delivery_attempts_outcome"),)
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    delivery_id: Mapped[UUID] = mapped_column(ForeignKey("deliveries.id", ondelete="CASCADE"), index=True)
    attempt: Mapped[int]
    status_code: Mapped[int | None] = mapped_column(SmallInteger)
    outcome: Mapped[str] = mapped_column(String(10))
    error: Mapped[str | None] = mapped_column(String(300))
    duration_ms: Mapped[int] = mapped_column(default=0)
    created_at: Mapped[datetime] = mapped_column(default=now)


class InboundReceipt(Base):
    """Replay protection for inbound webhooks: one row per (integration, sender event id)."""
    __tablename__ = "inbound_receipts"
    __table_args__ = (UniqueConstraint("integration_id", "event_id"),)
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    integration_id: Mapped[UUID] = mapped_column(ForeignKey("integrations.id", ondelete="CASCADE"))
    event_id: Mapped[str] = mapped_column(String(120))
    signed_at: Mapped[datetime]
    payload: Mapped[dict] = mapped_column(JSONB)
    received_at: Mapped[datetime] = mapped_column(default=now)


class StorageClaim(Base):
    """This database's half of a two-sided claim on a storage directory (the other half is a marker file in it).

    Cleanup runs only when both halves exist and match, so a directory is never cleaned by a database that did
    not claim it, even if a marker file is copied, edited or left behind.
    """
    __tablename__ = "storage_claims"
    kind: Mapped[str] = mapped_column(String(40), primary_key=True)
    root: Mapped[str] = mapped_column(Text)
    token: Mapped[str] = mapped_column(String(64))
    database_identity: Mapped[str] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(default=now)


# --- Tenant integrity -----------------------------------------------------------------------------------------
# Composite foreign keys (organization_id, parent_id) -> parent (organization_id, id): PostgreSQL rejects any row that
# points at another organization's agent, call, lead, knowledge source or integration. Mirrors migration 5a.
TENANT_PARENTS = ("agents", "calls", "leads", "knowledge_sources", "integrations", "integration_events")
TENANT_LINKS = (
    ("calls", "agent_id", "agents", None),
    ("recordings", "call_id", "calls", "CASCADE"),
    ("usage_events", "call_id", "calls", "SET NULL (call_id)"),
    ("summary_jobs", "call_id", "calls", "CASCADE"),
    ("agent_knowledge", "agent_id", "agents", "CASCADE"),
    ("agent_knowledge", "source_id", "knowledge_sources", "CASCADE"),
    ("leads", "agent_id", "agents", None),
    ("lead_calls", "lead_id", "leads", "CASCADE"),
    ("lead_calls", "call_id", "calls", "CASCADE"),
    ("appointments", "agent_id", "agents", None),
    ("appointments", "call_id", "calls", "SET NULL (call_id)"),
    ("appointments", "lead_id", "leads", "SET NULL (lead_id)"),
    ("pending_actions", "call_id", "calls", "CASCADE"),
    ("pending_actions", "agent_id", "agents", None),
    ("tool_executions", "call_id", "calls", "CASCADE"),
    ("deliveries", "integration_id", "integrations", "CASCADE"),
    ("deliveries", "event_id", "integration_events", "CASCADE"),
)


def _tenant_constraints():
    from sqlalchemy import ForeignKeyConstraint
    tables = Base.metadata.tables
    for name in TENANT_PARENTS:
        tables[name].append_constraint(UniqueConstraint("organization_id", "id", name=f"uq_{name}_org_id"))
    for table, column, parent, on_delete in TENANT_LINKS:
        tables[table].append_constraint(ForeignKeyConstraint(
            ["organization_id", column], [f"{parent}.organization_id", f"{parent}.id"],
            name=f"fk_{table}_{column}_same_org", ondelete=on_delete))


_tenant_constraints()
