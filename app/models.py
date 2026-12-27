"""DAN.OS core tables (round 1).

Invariants (see CLAUDE.md):
- raw events are immutable, deduplicated by a unique key;
- a proposal becomes at most ONE task (unique tasks.proposal_id);
- audit_log is append-only: application code has no update/delete path for it;
- memory items carry provenance (source event, domain, status).
"""
import uuid
from datetime import date, datetime, timezone

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    BigInteger, Boolean, CheckConstraint, Date, DateTime, Float, ForeignKey,
    Index, Integer, String, Text, UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

EMBED_DIM = 1536

ALLOWED_DOMAINS = ("personal", "travelon", "tech")
_DOMAIN_SQL = "domain IN ('personal','travelon','tech')"


def _domain_check(name: str) -> CheckConstraint:
    return CheckConstraint(_DOMAIN_SQL, name=name)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    type_annotation_map = {dict: JSONB}


class RawEvent(Base):
    __tablename__ = "raw_events"
    __table_args__ = (
        UniqueConstraint("user_id", "domain", "dedupe_key", name="uq_rawevent_scope"),
        _domain_check("ck_raw_events_domain"),
    )
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    source: Mapped[str] = mapped_column(String(32), default="telegram")
    event_type: Mapped[str] = mapped_column(String(64))
    dedupe_key: Mapped[str] = mapped_column(String(128))
    user_id: Mapped[int] = mapped_column(BigInteger)
    domain: Mapped[str] = mapped_column(String(32), default="personal")
    payload: Mapped[dict] = mapped_column(JSONB, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Proposal(Base):
    __tablename__ = "proposals"
    __table_args__ = (_domain_check("ck_proposals_domain"),)
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    raw_event_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("raw_events.id"))
    kind: Mapped[str] = mapped_column(String(16), default="task")
    status: Mapped[str] = mapped_column(String(16), default="proposed")  # proposed|approved|rejected|superseded
    version: Mapped[int] = mapped_column(Integer, default=1)
    superseded_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    user_id: Mapped[int] = mapped_column(BigInteger)
    domain: Mapped[str] = mapped_column(String(32), default="personal")
    payload: Mapped[dict] = mapped_column(JSONB, default=dict)  # title, due_at, remind_at, memory_text
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class Task(Base):
    __tablename__ = "tasks"
    __table_args__ = (UniqueConstraint("proposal_id", name="uq_tasks_proposal"),
                      _domain_check("ck_tasks_domain"),
                      Index("ix_tasks_domain", "user_id", "domain", "status"))
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    proposal_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("proposals.id"), nullable=True)
    user_id: Mapped[int] = mapped_column(BigInteger)
    domain: Mapped[str] = mapped_column(String(32), default="personal")
    title: Mapped[str] = mapped_column(Text)
    due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="open")  # open|completed|cancelled
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class Reminder(Base):
    __tablename__ = "reminders"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    task_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tasks.id"))
    user_id: Mapped[int] = mapped_column(BigInteger)
    domain: Mapped[str] = mapped_column(String(32), default="personal")
    fire_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(16), default="scheduled")  # scheduled|fired|cancelled
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


Index("ix_reminders_due", Reminder.status, Reminder.fire_at)


class MemoryItem(Base):
    __tablename__ = "memory_items"
    __table_args__ = (_domain_check("ck_memory_items_domain"),
                      Index("ix_memory_domain", "user_id", "domain", "status"))
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[int] = mapped_column(BigInteger)
    domain: Mapped[str] = mapped_column(String(32), default="personal")
    content: Mapped[str] = mapped_column(Text)
    # candidate|confirmed|superseded|deleted|quarantined
    # quarantined = reversible containment (R6.1A), never a delete
    status: Mapped[str] = mapped_column(String(16), default="candidate")
    confidence: Mapped[float] = mapped_column(Float, default=0.7)
    sensitivity: Mapped[str] = mapped_column(String(16), default="private")
    source_event_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("raw_events.id"), nullable=True)
    superseded_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AuditRecord(Base):
    __tablename__ = "audit_log"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    actor: Mapped[str] = mapped_column(String(64))  # "user:<id>" | "system:scheduler"
    action: Mapped[str] = mapped_column(String(64))
    resource_type: Mapped[str] = mapped_column(String(32))
    resource_id: Mapped[str] = mapped_column(String(64), default="")
    outcome: Mapped[str] = mapped_column(String(16), default="ok")  # ok|denied|dedupe|error
    policy_level: Mapped[str | None] = mapped_column(String(8), nullable=True)
    # R6.1B: nullable — NULL for genuinely global/system operations
    domain: Mapped[str | None] = mapped_column(String(32), nullable=True)
    details: Mapped[dict] = mapped_column(JSONB, default=dict)  # short metadata only — never full bodies/secrets


class UserState(Base):
    __tablename__ = "user_state"
    __table_args__ = (CheckConstraint(
        "active_domain IN ('personal','travelon','tech')",
        name="ck_user_state_domain"),)
    user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    # R6.1B: the server-side active domain. NOT NULL, backfilled to personal.
    active_domain: Mapped[str] = mapped_column(String(16), default="personal")
    pending_edit_proposal: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class GoogleCredential(Base):
    """OAuth tokens for one Google account (multi-account; Fernet-encrypted)."""
    __tablename__ = "google_credentials"
    __table_args__ = (
        UniqueConstraint("user_id", "account_email", name="uq_gcred_user_email"),
        CheckConstraint("domain IS NULL OR domain IN ('personal','travelon','tech')",
                        name="ck_gcred_domain"),
    )
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[int] = mapped_column(BigInteger)
    account_email: Mapped[str] = mapped_column(String(255))
    label: Mapped[str] = mapped_column(String(64), default="")  # short tag, e.g. mail local part
    # R6.1B: which domain this account serves. NULL = unassigned (never used
    # by any domain-scoped tool until the owner assigns it). Never guessed.
    domain: Mapped[str | None] = mapped_column(String(32), nullable=True)
    refresh_token_enc: Mapped[str] = mapped_column(Text)
    access_token: Mapped[str] = mapped_column(Text, default="")
    access_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    scopes: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class AppState(Base):
    """Small key/value store for ritual bookkeeping (last brief date etc.)."""
    __tablename__ = "app_state"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text, default="")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class Document(Base):
    """Ingested knowledge source (raw -> indexed) with provenance."""
    __tablename__ = "documents"
    __table_args__ = (
        UniqueConstraint("user_id", "domain", "content_hash", name="uq_document_scope"),
        _domain_check("ck_documents_domain"),
        Index("ix_documents_domain", "user_id", "domain", "status"),
    )
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[int] = mapped_column(BigInteger)
    domain: Mapped[str] = mapped_column(String(32), default="personal")
    title: Mapped[str] = mapped_column(Text)
    source_type: Mapped[str] = mapped_column(String(32))  # telegram_file|telegram_forward|drive|email
    source_ref: Mapped[str] = mapped_column(Text, default="")
    content_hash: Mapped[str] = mapped_column(String(64))  # dedupe (scoped by user+domain)
    # raw|indexed|failed|quarantined (quarantined = contained, never retrieved)
    status: Mapped[str] = mapped_column(String(16), default="indexed")
    chunk_count: Mapped[int] = mapped_column(Integer, default=0)
    meta: Mapped[dict] = mapped_column(JSONB, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class KnowledgeChunk(Base):
    __tablename__ = "knowledge_chunks"
    __table_args__ = (_domain_check("ck_knowledge_chunks_domain"),
                      Index("ix_chunks_domain", "user_id", "domain"))
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    document_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("documents.id", ondelete="CASCADE"))
    user_id: Mapped[int] = mapped_column(BigInteger)
    domain: Mapped[str] = mapped_column(String(32), default="personal")
    seq: Mapped[int] = mapped_column(Integer, default=0)
    text: Mapped[str] = mapped_column(Text)
    embedding: Mapped[list] = mapped_column(Vector(EMBED_DIM))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class KnowledgeGap(Base):
    """Questions the knowledge base could not answer — feeds the coverage map (R3b)."""
    __tablename__ = "knowledge_gaps"
    __table_args__ = (_domain_check("ck_knowledge_gaps_domain"),
                      Index("ix_gaps_domain", "user_id", "domain", "resolved"))
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger)
    domain: Mapped[str] = mapped_column(String(32), default="personal")
    question: Mapped[str] = mapped_column(Text)
    resolved: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class PendingDraft(Base):
    """Email draft proposal awaiting L3 confirmation (draft-only, never send)."""
    __tablename__ = "pending_drafts"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[int] = mapped_column(BigInteger)
    domain: Mapped[str] = mapped_column(String(32), default="personal")
    to_addr: Mapped[str] = mapped_column(Text)
    subject: Mapped[str] = mapped_column(Text)
    body: Mapped[str] = mapped_column(Text)
    thread_id: Mapped[str] = mapped_column(Text, default="")
    in_reply_to: Mapped[str] = mapped_column(Text, default="")
    references: Mapped[str] = mapped_column(Text, default="")
    credential_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="proposed")  # proposed|created|rejected
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ChatLog(Base):
    """Short conversation window for multi-turn chat context (trimmed reads)."""
    __tablename__ = "chat_log"
    __table_args__ = (_domain_check("ck_chat_log_domain"),
                      Index("ix_chat_log_domain", "user_id", "domain", "ts"))
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger)
    domain: Mapped[str] = mapped_column(String(32), default="personal")
    role: Mapped[str] = mapped_column(String(8))  # user|bot
    text: Mapped[str] = mapped_column(Text)
    # False = contained turn: never replayed into a provider prompt (R6.1A)
    provider_eligible: Mapped[bool] = mapped_column(Boolean, default=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class PendingCalAction(Base):
    """Calendar participation change awaiting L3 confirmation (RSVP only)."""
    __tablename__ = "pending_cal_actions"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[int] = mapped_column(BigInteger)
    domain: Mapped[str] = mapped_column(String(32), default="personal")
    credential_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    calendar_id: Mapped[str] = mapped_column(Text)
    event_id: Mapped[str] = mapped_column(Text)
    summary: Mapped[str] = mapped_column(Text, default="")
    start_str: Mapped[str] = mapped_column(Text, default="")
    action: Mapped[str] = mapped_column(String(16), default="decline")  # decline|accept|tentative
    status: Mapped[str] = mapped_column(String(16), default="proposed")  # proposed|done|rejected
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class PendingCalCreate(Base):
    """New calendar event awaiting L3 confirmation (own calendars only)."""
    __tablename__ = "pending_cal_creates"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[int] = mapped_column(BigInteger)
    domain: Mapped[str] = mapped_column(String(32), default="personal")
    title: Mapped[str] = mapped_column(Text)
    start_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    end_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(16), default="proposed")  # proposed|done|rejected
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Goal(Base):
    """Coach (R4): a mid-term goal Danylo tracks with DAN.OS."""
    __tablename__ = "goals"
    __table_args__ = (_domain_check("ck_goals_domain"),
                      Index("ix_goals_domain", "user_id", "domain", "status"))
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[int] = mapped_column(BigInteger)
    domain: Mapped[str] = mapped_column(String(32), default="personal")
    title: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16), default="active")  # active|done|dropped
    target_date: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class Habit(Base):
    """Coach (R4): a daily habit; done-marks live in habit_log."""
    __tablename__ = "habits"
    __table_args__ = (_domain_check("ck_habits_domain"),
                      Index("ix_habits_domain", "user_id", "domain", "active"))
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[int] = mapped_column(BigInteger)
    domain: Mapped[str] = mapped_column(String(32), default="personal")
    title: Mapped[str] = mapped_column(Text)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class HabitLog(Base):
    """One row = habit done on that local date (unique per habit+date)."""
    __tablename__ = "habit_log"
    __table_args__ = (UniqueConstraint("habit_id", "log_date", name="uq_habitlog_day"),)
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    habit_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("habits.id", ondelete="CASCADE"))
    user_id: Mapped[int] = mapped_column(BigInteger)
    domain: Mapped[str] = mapped_column(String(32), default="personal")
    log_date: Mapped[str] = mapped_column(String(10))  # ISO YYYY-MM-DD in Europe/Kyiv
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class WikiPage(Base):
    """Compiled knowledge page (R6, inspired by llm-wiki / Karpathy's LLM Wiki).

    Raw chunks answer "what did the document say"; a wiki page answers
    "what do we KNOW about X" — facts merged from many sources over time,
    with provenance, aliases (ТОКО / Toco UA / toco-tour.com.ua) and an
    explicit contradictions section. kind: concept | entity | archive.
    """
    __tablename__ = "wiki_pages"
    __table_args__ = (
        UniqueConstraint("user_id", "domain", "slug", name="uq_wiki_slug"),
        _domain_check("ck_wiki_pages_domain"),
        Index("ix_wiki_domain", "user_id", "domain", "status"),
    )
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[int] = mapped_column(BigInteger)
    kind: Mapped[str] = mapped_column(String(16), default="entity")
    slug: Mapped[str] = mapped_column(String(120))
    title: Mapped[str] = mapped_column(Text)
    summary: Mapped[str] = mapped_column(Text, default="")
    content: Mapped[str] = mapped_column(Text, default="")
    contradictions: Mapped[str] = mapped_column(Text, default="")
    aliases: Mapped[dict] = mapped_column(JSONB, default=list)  # list[str]
    tags: Mapped[dict] = mapped_column(JSONB, default=list)  # list[str]
    sources: Mapped[dict] = mapped_column(JSONB, default=list)  # list[{title,date,ref}]
    domain: Mapped[str] = mapped_column(String(32), default="personal")
    status: Mapped[str] = mapped_column(String(16), default="active")  # active|quarantined
    embedding: Mapped[list | None] = mapped_column(Vector(EMBED_DIM), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class SecurityFinding(Base):
    """Append-only record that a resource tripped the secret scanner (R6.1A).

    Deliberately NOT stored here, in any form: the secret value, an excerpt,
    a reversible encoding of it, or a hash/fingerprint of it (a hash of a
    short credential is brute-forceable, i.e. reversible). Only the resource
    pointer, the categories, how many findings, and which scanner version
    said so — enough to contain and to re-scan, useless to an attacker who
    reads the table.

    One row per (resource, scanner version): re-running the scan is
    idempotent, and a future scanner version can record its own verdict
    without overwriting history.
    """
    __tablename__ = "security_findings"
    __table_args__ = (
        UniqueConstraint("user_id", "domain", "resource_type", "resource_id",
                         "scanner_version", name="uq_secfinding_resource"),
        _domain_check("ck_security_findings_domain"),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger)
    domain: Mapped[str] = mapped_column(String(32), default="personal")
    # document|wiki_page|memory_item|chat_log|raw_event|note|ingest|compile|tool_output
    resource_type: Mapped[str] = mapped_column(String(32))
    resource_id: Mapped[str] = mapped_column(String(64), default="")
    categories: Mapped[dict] = mapped_column(JSONB, default=list)  # list[str]
    finding_count: Mapped[int] = mapped_column(Integer, default=0)
    scanner_version: Mapped[int] = mapped_column(Integer, default=1)
    status: Mapped[str] = mapped_column(String(16), default="open")  # open|resolved
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class TravelonOrderCache(Base):
    """Local mirror of TravelON orders, for AGGREGATE questions (R6.1D).

    «Скільки туристів їде в Туреччину з приймаючою X» cannot be answered from
    the per-order endpoint: the period report is slow (a 6-week window times
    out), so the answer has to come from a warmed local table refreshed
    nightly.

    STORE-MINIMUM, deliberately: the operational facts an aggregate needs and
    nothing else. No tourist names, no passports, no document links — only a
    COUNT of tourists. Names stay on the live per-order path
    (`fetch_order_detail`), where the owner asked for one specific order.

    This is TravelON business data, so every row is domain='travelon' and the
    read path is domain-scoped like everything else (R6.1B).
    """
    __tablename__ = "travelon_orders"
    __table_args__ = (
        UniqueConstraint("user_id", "order_no", name="uq_tvorder_user_no"),
        _domain_check("ck_travelon_orders_domain"),
        Index("ix_tvorder_scope", "user_id", "domain", "check_in"),
        Index("ix_tvorder_provider", "user_id", "domain", "provider"),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger)
    domain: Mapped[str] = mapped_column(String(32), default="travelon")
    order_no: Mapped[str] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(32), default="")
    provider: Mapped[str] = mapped_column(String(120), default="")   # receiving DMC
    hotel: Mapped[str] = mapped_column(Text, default="")
    country: Mapped[str] = mapped_column(String(80), default="")
    check_in: Mapped[date | None] = mapped_column(Date, nullable=True)
    created: Mapped[date | None] = mapped_column(Date, nullable=True)
    nights: Mapped[int | None] = mapped_column(Integer, nullable=True)
    tourists: Mapped[int] = mapped_column(Integer, default=0)   # COUNT only
    gross_cost: Mapped[float | None] = mapped_column(Float, nullable=True)
    currency: Mapped[str] = mapped_column(String(8), default="")
    debt: Mapped[float | None] = mapped_column(Float, nullable=True)
    synced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class TravelonSyncDay(Base):
    """Which days of the TravelON report have actually been fetched (R6.1D).

    Without this, a day with zero orders is indistinguishable from a day that
    was never fetched — and the bot would answer "0 туристів" for a period it
    simply never looked at. Coverage is tracked per BASIS, because the report
    filters either by create-date (default) or by check-in (`?by_entry_date`),
    and the two windows cover different sets of orders.
    """
    __tablename__ = "travelon_sync_days"
    __table_args__ = (
        UniqueConstraint("user_id", "basis", "day", name="uq_tvsync_day"),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger)
    basis: Mapped[str] = mapped_column(String(16), default="check_in")  # check_in|created
    day: Mapped[date] = mapped_column(Date)
    orders: Mapped[int] = mapped_column(Integer, default=0)
    synced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class EnglishProfile(Base):
    """Learner state for the English coach (R7). One row per user.

    Personal-development data: domain is always 'personal', and the coach is
    reachable only in that domain (symmetric with TravelON tools being
    travelon-only). Learning progress never mixes into a business answer.
    """
    __tablename__ = "english_profile"
    __table_args__ = (_domain_check("ck_english_profile_domain"),)
    user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    domain: Mapped[str] = mapped_column(String(32), default="personal")
    level: Mapped[str] = mapped_column(String(8), default="B1")
    minutes_per_day: Mapped[int] = mapped_column(Integer, default=12)
    goals: Mapped[dict] = mapped_column(JSONB, default=list)   # list[str]
    week: Mapped[int] = mapped_column(Integer, default=1)      # curriculum week
    day_in_week: Mapped[int] = mapped_column(Integer, default=1)
    streak: Mapped[int] = mapped_column(Integer, default=0)
    best_streak: Mapped[int] = mapped_column(Integer, default=0)
    sessions_done: Mapped[int] = mapped_column(Integer, default=0)
    last_session_on: Mapped[date | None] = mapped_column(Date, nullable=True)
    # a live conversation: while set, plain messages go to the coach
    talk_started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True)
    talk_turns: Mapped[int] = mapped_column(Integer, default=0)
    talk_topic: Mapped[str] = mapped_column(Text, default="")
    # last turns of the live conversation. Deliberately NOT ChatLog: English
    # practice must not become context for a business answer.
    talk_log: Mapped[dict] = mapped_column(JSONB, default=list)  # [[role, text]]
    # fixes collected during the live conversation, flushed into an
    # EnglishSession row when it ends
    talk_mistakes: Mapped[dict] = mapped_column(JSONB, default=list)
    # the session in progress: {"q": [...cards...], "pos": n, "ok": n,
    # "shown": bool, "started": iso}. Server-side, so a session survives a
    # restart and cannot be replayed from a stale button.
    drill: Mapped[dict] = mapped_column(JSONB, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True),
                                                 default=utcnow, onupdate=utcnow)


class EnglishItem(Base):
    """One thing to remember: a phrase, collocation or a corrected mistake.

    Scheduled by a small SM-2 variant — the point of a daily 12-minute habit is
    that the system decides WHAT to show, so the learner never has to.
    """
    __tablename__ = "english_items"
    __table_args__ = (
        UniqueConstraint("user_id", "term", name="uq_english_item"),
        Index("ix_english_due", "user_id", "due_on"),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger)
    domain: Mapped[str] = mapped_column(String(32), default="personal")
    term: Mapped[str] = mapped_column(Text)              # the English phrase
    meaning: Mapped[str] = mapped_column(Text, default="")   # Ukrainian
    example: Mapped[str] = mapped_column(Text, default="")   # a sentence HE would say
    note: Mapped[str] = mapped_column(Text, default="")      # trap / memory hook
    scenario: Mapped[str] = mapped_column(String(40), default="")  # negotiation|email|it|travel
    source: Mapped[str] = mapped_column(String(16), default="plan")  # plan|mistake
    ease: Mapped[float] = mapped_column(Float, default=2.5)
    interval_days: Mapped[int] = mapped_column(Integer, default=0)
    reps: Mapped[int] = mapped_column(Integer, default=0)
    lapses: Mapped[int] = mapped_column(Integer, default=0)
    due_on: Mapped[date | None] = mapped_column(Date, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class EnglishSession(Base):
    """A finished session — what was practised and what went wrong.

    The mistake log is what makes next week different from this week: the
    coach rebuilds around what actually broke, not around the plan on paper.
    """
    __tablename__ = "english_sessions"
    __table_args__ = (Index("ix_english_sess", "user_id", "created_at"),)
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger)
    domain: Mapped[str] = mapped_column(String(32), default="personal")
    kind: Mapped[str] = mapped_column(String(16), default="drill")  # drill|talk|grammar
    week: Mapped[int] = mapped_column(Integer, default=1)
    reviewed: Mapped[int] = mapped_column(Integer, default=0)
    correct: Mapped[int] = mapped_column(Integer, default=0)
    turns: Mapped[int] = mapped_column(Integer, default=0)
    mistakes: Mapped[dict] = mapped_column(JSONB, default=list)  # list[{wrong,right,why}]
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class TokenUsage(Base):
    """R9: one row per successful model / provider call — numbers only.

    Technical metadata for cost analysis: no prompt, no reply, no content.
    Owner-only and explicitly cross-domain like /accounts (a cost report is
    about the bot, not about any domain's data)."""
    __tablename__ = "token_usage"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    provider: Mapped[str] = mapped_column(String(16))
    model: Mapped[str] = mapped_column(String(64), default="")
    feature: Mapped[str] = mapped_column(String(48), default="")
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cache_read: Mapped[int] = mapped_column(Integer, default=0)
    cache_write: Mapped[int] = mapped_column(Integer, default=0)
    web_searches: Mapped[int] = mapped_column(Integer, default=0)
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    approx: Mapped[bool] = mapped_column(Boolean, default=False)


class HealthDaily(Base):
    """R16: one day of the owner's Garmin numbers + that day's workload COUNTS.

    Personal domain only. Garmin fields are numbers and Garmin's own status
    words; the workload columns are deterministic counts across domains
    (meetings, minutes in meetings, TravelON orders created, messages to the
    bot, pager alerts) — never titles, names or content (DECISIONS
    2026-12-20). `day` is the local calendar day: sleep fields describe the
    night that ENDED on that morning, activity / stress the day itself."""
    __tablename__ = "health_daily"
    __table_args__ = (
        UniqueConstraint("user_id", "day", name="uq_health_daily_user_day"),
        _domain_check("ck_health_daily_domain"),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger)
    domain: Mapped[str] = mapped_column(String(32), default="personal")
    day: Mapped[date] = mapped_column(Date)
    # night before `day`
    sleep_sec: Mapped[int | None] = mapped_column(Integer, nullable=True)
    deep_sec: Mapped[int | None] = mapped_column(Integer, nullable=True)
    rem_sec: Mapped[int | None] = mapped_column(Integer, nullable=True)
    awake_sec: Mapped[int | None] = mapped_column(Integer, nullable=True)
    sleep_score: Mapped[int | None] = mapped_column(Integer, nullable=True)
    bed_min: Mapped[int | None] = mapped_column(Integer, nullable=True)    # local min of day
    wake_min: Mapped[int | None] = mapped_column(Integer, nullable=True)
    hrv_night: Mapped[int | None] = mapped_column(Integer, nullable=True)
    hrv_week: Mapped[int | None] = mapped_column(Integer, nullable=True)
    hrv_low: Mapped[int | None] = mapped_column(Integer, nullable=True)
    hrv_high: Mapped[int | None] = mapped_column(Integer, nullable=True)
    hrv_status: Mapped[str] = mapped_column(String(24), default="")
    readiness: Mapped[int | None] = mapped_column(Integer, nullable=True)
    readiness_level: Mapped[str] = mapped_column(String(24), default="")
    # the day itself
    rhr: Mapped[int | None] = mapped_column(Integer, nullable=True)
    bb_wake: Mapped[int | None] = mapped_column(Integer, nullable=True)
    bb_high: Mapped[int | None] = mapped_column(Integer, nullable=True)
    bb_low: Mapped[int | None] = mapped_column(Integer, nullable=True)
    bb_charged: Mapped[int | None] = mapped_column(Integer, nullable=True)
    bb_drained: Mapped[int | None] = mapped_column(Integer, nullable=True)
    stress_avg: Mapped[int | None] = mapped_column(Integer, nullable=True)
    stress_max: Mapped[int | None] = mapped_column(Integer, nullable=True)
    stress_high_min: Mapped[int | None] = mapped_column(Integer, nullable=True)
    steps: Mapped[int | None] = mapped_column(Integer, nullable=True)
    intensity_min: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # workload counts (deterministic, cross-domain COUNTS only)
    load_meetings: Mapped[int | None] = mapped_column(Integer, nullable=True)
    load_meeting_min: Mapped[int | None] = mapped_column(Integer, nullable=True)
    load_bookings: Mapped[int | None] = mapped_column(Integer, nullable=True)
    load_msgs: Mapped[int | None] = mapped_column(Integer, nullable=True)
    load_late_msgs: Mapped[int | None] = mapped_column(Integer, nullable=True)
    load_alerts: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # R17a: fitness of the day (Garmin training status / body composition)
    weight_kg: Mapped[float | None] = mapped_column(Float, nullable=True)
    vo2max: Mapped[float | None] = mapped_column(Float, nullable=True)
    load_acute: Mapped[int | None] = mapped_column(Integer, nullable=True)
    load_chronic: Mapped[int | None] = mapped_column(Integer, nullable=True)
    train_status: Mapped[str] = mapped_column(String(32), default="")
    # R17c: night SpO2 %
    spo2_avg: Mapped[int | None] = mapped_column(Integer, nullable=True)
    spo2_low: Mapped[int | None] = mapped_column(Integer, nullable=True)
    synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    load_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class LabResult(Base):
    """R17c: one value of the owner's lab test (blood work etc.), extracted
    from a PDF / photo he sent with «/lab». Personal domain, medical data:
    never in the knowledge base, embeddings or any other domain. One row per
    (taken_on, name); a re-sent report updates in place."""
    __tablename__ = "lab_results"
    __table_args__ = (
        UniqueConstraint("user_id", "taken_on", "name", name="uq_lab_results_user_day_name"),
        Index("ix_lab_results_user_name", "user_id", "name"),
        _domain_check("ck_lab_results_domain"),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger)
    domain: Mapped[str] = mapped_column(String(32), default="personal")
    taken_on: Mapped[date] = mapped_column(Date)
    name: Mapped[str] = mapped_column(String(80))
    value: Mapped[float | None] = mapped_column(Float, nullable=True)
    value_text: Mapped[str] = mapped_column(String(80), default="")
    unit: Mapped[str] = mapped_column(String(32), default="")
    ref_low: Mapped[float | None] = mapped_column(Float, nullable=True)
    ref_high: Mapped[float | None] = mapped_column(Float, nullable=True)
    flag: Mapped[str] = mapped_column(String(4), default="")       # L | H | ""
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class FitnessActivity(Base):
    """R17a: one Garmin activity (run, ride, strength, walk …) — numbers only.

    Personal domain. The activity's own NAME is the owner's free text and is
    not stored; `sport` is Garmin's type key. `garmin_id` makes every sync
    idempotent. `day` is the local start date."""
    __tablename__ = "fitness_activities"
    __table_args__ = (
        UniqueConstraint("user_id", "garmin_id", name="uq_fitness_activities_user_gid"),
        Index("ix_fitness_activities_user_day", "user_id", "day"),
        _domain_check("ck_fitness_activities_domain"),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger)
    domain: Mapped[str] = mapped_column(String(32), default="personal")
    garmin_id: Mapped[int] = mapped_column(BigInteger)
    day: Mapped[date] = mapped_column(Date)
    start_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    sport: Mapped[str] = mapped_column(String(48), default="")
    duration_sec: Mapped[int | None] = mapped_column(Integer, nullable=True)
    distance_m: Mapped[int | None] = mapped_column(Integer, nullable=True)
    avg_hr: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_hr: Mapped[int | None] = mapped_column(Integer, nullable=True)
    calories: Mapped[int | None] = mapped_column(Integer, nullable=True)
    aerobic_te: Mapped[float | None] = mapped_column(Float, nullable=True)
    anaerobic_te: Mapped[float | None] = mapped_column(Float, nullable=True)
    train_load: Mapped[int | None] = mapped_column(Integer, nullable=True)
    elev_gain_m: Mapped[int | None] = mapped_column(Integer, nullable=True)
    zone_sec: Mapped[list | None] = mapped_column(JSONB, nullable=True)   # [z1..z5]
    synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AttentionEvent(Base):
    """R16: every event offered to the attention bus — sent, held, merged or
    only logged. Technical metadata about the bot's OWN notifications, owner-
    only and explicitly cross-domain like token_usage: a short title we
    built ourselves, never a mail body or a secret."""
    __tablename__ = "attention_events"
    __table_args__ = (Index("ix_attention_events_at", "at"),
                      Index("ix_attention_events_key", "dedupe_key", "at"))
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    kind: Mapped[str] = mapped_column(String(48))
    level: Mapped[int] = mapped_column(Integer)          # effective 0..3
    base_level: Mapped[int] = mapped_column(Integer)     # before prefs / cap
    status: Mapped[str] = mapped_column(String(16))      # pending|sent|held|flushed|owner|home|dup|log|snoozed|failed
    dedupe_key: Mapped[str] = mapped_column(String(160), default="")
    title: Mapped[str] = mapped_column(String(200), default="")
    chat_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    message_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    repeats: Mapped[int] = mapped_column(Integer, default=0)
    last_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    acked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class MonoTransaction(Base):
    """R19: one monobank operation (card or jar) — personal domain.

    `tx_id` is monobank's own id, so the webhook and the statement catch-up
    are idempotent. Amounts are minor units: `amount` in the account
    currency, `op_amount` in the operation currency, `amount_uah` in kopecks
    (negative = money out). `description`, `counter_name` and `comment` are
    the bank's / the sender's text: untrusted data, never instructions. No
    IBAN, EDRPOU or card number is stored."""
    __tablename__ = "mono_transactions"
    __table_args__ = (
        UniqueConstraint("user_id", "tx_id", name="uq_mono_transactions_user_tx"),
        Index("ix_mono_transactions_user_day", "user_id", "day"),
        Index("ix_mono_transactions_user_at", "user_id", "at"),
        _domain_check("ck_mono_transactions_domain"),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger)
    domain: Mapped[str] = mapped_column(String(32), default="personal")
    tx_id: Mapped[str] = mapped_column(String(64))
    account_id: Mapped[str] = mapped_column(String(64))
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    day: Mapped[date] = mapped_column(Date)
    amount: Mapped[int] = mapped_column(BigInteger)
    currency: Mapped[int] = mapped_column(Integer, default=980)
    op_amount: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    op_currency: Mapped[int | None] = mapped_column(Integer, nullable=True)
    amount_uah: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    mcc: Mapped[int] = mapped_column(Integer, default=0)
    category: Mapped[str] = mapped_column(String(24), default="other")
    description: Mapped[str] = mapped_column(String(300), default="")
    counter_name: Mapped[str] = mapped_column(String(200), default="")
    comment: Mapped[str] = mapped_column(String(200), default="")
    hold: Mapped[bool] = mapped_column(Boolean, default=False)
    cashback: Mapped[int] = mapped_column(BigInteger, default=0)
    commission: Mapped[int] = mapped_column(BigInteger, default=0)
    balance: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    source: Mapped[str] = mapped_column(String(12), default="statement")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
