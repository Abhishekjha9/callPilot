from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import BigInteger, Boolean, CheckConstraint, Computed, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB, TSVECTOR
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from .database import now

ALEX_ID = UUID("095ff21f-c5e2-4569-89a9-78bd8ba297b3")


class Base(DeclarativeBase):
    type_annotation_map = {datetime: DateTime(timezone=True)}


class Agent(Base):
    __tablename__ = "agents"
    __table_args__ = (CheckConstraint("max_duration_seconds BETWEEN 30 AND 7200 AND language = 'en'",
                                      name="ck_agents_voice_limits"),)
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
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


class Call(Base):
    __tablename__ = "calls"
    __table_args__ = (
        CheckConstraint("status IN ('connecting','active','completed','failed','interrupted')"),
        CheckConstraint("recording_status IN ('disabled','pending','ready','failed','incomplete','deleted')"),
        CheckConstraint("duration_seconds >= 0"),
        CheckConstraint("recording_consent IN ('undecided', 'declined', 'granted')", name="ck_calls_recording_consent"),
        Index("ix_calls_status_created", "status", "created_at"),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    agent_id: Mapped[UUID] = mapped_column(ForeignKey("agents.id"), index=True)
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
    created_at: Mapped[datetime] = mapped_column(default=now, index=True)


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
        CheckConstraint("status IN ('pending','ready','failed','incomplete','deleted')"),
        CheckConstraint("consent_status = 'granted' AND size_bytes >= 0 AND duration_seconds >= 0"),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    call_id: Mapped[UUID] = mapped_column(ForeignKey("calls.id", ondelete="CASCADE"), unique=True)
    storage_path: Mapped[str | None] = mapped_column(String(100), unique=True)
    mime_type: Mapped[str | None] = mapped_column(String(45))
    duration_seconds: Mapped[int] = mapped_column(default=0)
    size_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    status: Mapped[str] = mapped_column(String(20), default="pending")
    consent_status: Mapped[str] = mapped_column(String(10), default="granted")
    created_at: Mapped[datetime] = mapped_column(default=now, index=True)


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
    status: Mapped[str] = mapped_column(String(10), default="queued")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    available_at: Mapped[datetime] = mapped_column(default=now)
    lease_id: Mapped[UUID | None]
    error: Mapped[str | None] = mapped_column(Text)



class KnowledgeSource(Base):
    __tablename__ = "knowledge_sources"
    __table_args__ = (CheckConstraint("kind IN ('txt','md','pdf','faq')"),)
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    name: Mapped[str] = mapped_column(String(150))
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
    agent_id: Mapped[UUID] = mapped_column(ForeignKey("agents.id", ondelete="CASCADE"), primary_key=True)
    source_id: Mapped[UUID] = mapped_column(ForeignKey("knowledge_sources.id", ondelete="CASCADE"), primary_key=True,
                                          index=True)


LEAD_STATUSES = ("new", "qualified", "interested", "follow_up", "converted", "not_interested")


class Lead(Base):
    __tablename__ = "leads"
    __table_args__ = (CheckConstraint("status IN ('new','qualified','interested','follow_up','converted','not_interested')"),
                      Index("ix_leads_status_created", "status", "created_at"))
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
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
    call_id: Mapped[UUID] = mapped_column(ForeignKey("calls.id", ondelete="CASCADE"), primary_key=True)
    lead_id: Mapped[UUID] = mapped_column(ForeignKey("leads.id", ondelete="CASCADE"), index=True)
