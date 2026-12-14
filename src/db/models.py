"""SQLAlchemy ORM models for PostgreSQL persistence."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from uuid import UUID as PyUUID, uuid4

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Float,
    Index,
    Integer,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, declarative_base, mapped_column

Base = declarative_base()


class TokenRateLimitRecord(Base):
    """Token rate limit records for sliding window calculation."""

    __tablename__ = "token_rate_limit_records"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default="CURRENT_TIMESTAMP",
        index=True,
    )
    input_tokens: Mapped[int] = mapped_column(Integer, nullable=False)


class QueryAuditLogRecord(Base):
    """Complete audit trail of query executions."""

    __tablename__ = "query_audit_log_records"

    query_id: Mapped[PyUUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default="CURRENT_TIMESTAMP",
        index=True,
    )
    question: Mapped[str] = mapped_column(String, nullable=False)
    response: Mapped[str | None] = mapped_column(String, nullable=True)
    metadata_json: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB, nullable=True
    )  # includes llm_requests, tool_calls, verifications, cache tokens
    total_latency_ms: Mapped[float | None] = mapped_column(Float, nullable=True)
    email: Mapped[str | None] = mapped_column(String(256), nullable=True)


class SchemaFileChecksum(Base):
    """Track checksums of schema files to avoid redundant memory population."""

    __tablename__ = "schema_file_checksums"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    database_key: Mapped[str] = mapped_column(
        String(256), nullable=False
    )  # e.g., 'ad_model'
    file_type: Mapped[str] = mapped_column(
        String(50), nullable=False
    )  # 'ddl', 'playbook', 'description'
    file_path: Mapped[str] = mapped_column(String, nullable=False)  # Full path to file
    checksum: Mapped[str] = mapped_column(String(64), nullable=False)  # SHA256 hex
    last_loaded: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc)
    )

    __table_args__ = (
        Index("idx_schema_file_checksums_db", "database_key"),
        UniqueConstraint("database_key", "file_type", name="uq_db_file_type"),
    )


class AgentMemory(Base):
    """Agent memories with a query embedding for semantic search."""

    __tablename__ = "agent_memories"

    memory_id: Mapped[PyUUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid4
    )
    database_key: Mapped[str] = mapped_column(String(256), nullable=False)
    memory_type: Mapped[str] = mapped_column(String(10), nullable=False)
    context_type: Mapped[str] = mapped_column(
        String(50), nullable=False, default="general"
    )
    embedding_query: Mapped[Any] = mapped_column(
        Vector(1024), nullable=True
    )  # General query semantics
    question: Mapped[str | None] = mapped_column(String, nullable=True)
    tool_name: Mapped[str | None] = mapped_column(String(256), nullable=True)
    args_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    content: Mapped[str | None] = mapped_column(String, nullable=True)
    success: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    metadata_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default="CURRENT_TIMESTAMP",
        index=True,
    )

    __table_args__ = (
        Index("idx_agent_memory_database", "database_key"),
        Index("idx_agent_memory_type", "memory_type"),
    )


class QueryFeedback(Base):
    """User feedback on query responses (thumbs up/down)."""

    __tablename__ = "query_feedback"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    query_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    rating: Mapped[bool] = mapped_column(
        Boolean, nullable=False
    )  # True = thumbs up, False = thumbs down
    email: Mapped[str | None] = mapped_column(String(256), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default="CURRENT_TIMESTAMP",
    )


class AsyncJobRecord(Base):
    """Durable state for Playground and learning refinement jobs."""

    __tablename__ = "async_job_records"

    job_id: Mapped[PyUUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    job_type: Mapped[str] = mapped_column(String(64), nullable=False)
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    events: Mapped[list[Any]] = mapped_column(JSONB, nullable=False, default=list)
    sequence: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    result: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    error: Mapped[str | None] = mapped_column(String, nullable=True)
    control_action: Mapped[str | None] = mapped_column(String(24), nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    lease_owner: Mapped[str | None] = mapped_column(String(36), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), index=True, nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default="CURRENT_TIMESTAMP"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default="CURRENT_TIMESTAMP"
    )
    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class PlaygroundConversationRecord(Base):
    """Shareable Playground transcript snapshots, keyed by an unguessable UUID."""

    __tablename__ = "playground_conversations"

    conversation_id: Mapped[PyUUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True
    )
    messages: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, default=list
    )
    # AES-256-GCM encrypted secret clipboard retained for the conversation lifecycle only;
    # never returned in API responses or audit logs.
    secret_clipboard_blob: Mapped[str | None] = mapped_column(String, nullable=True)
    # Tokenized KV evidence store (full tool payloads with {{secret:...}} refs)
    # retained for the conversation lifecycle so follow-up turns can query prior evidence.
    evidence_store_blob: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default="CURRENT_TIMESTAMP"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default="CURRENT_TIMESTAMP"
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )


class SlackThreadStoreRecord(Base):
    """Per-thread secret clipboard and tokenized KV evidence store for Slack."""

    __tablename__ = "slack_thread_stores"

    thread_key: Mapped[str] = mapped_column(String(256), primary_key=True)
    # AES-256-GCM encrypted secret clipboard retained for the thread lifecycle only.
    secret_clipboard_blob: Mapped[str | None] = mapped_column(String, nullable=True)
    # Tokenized KV evidence store (full tool payloads with {{secret:...}} refs).
    evidence_store_blob: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default="CURRENT_TIMESTAMP"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default="CURRENT_TIMESTAMP"
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )


class ToolRecommendationWeight(Base):
    """Sparse online weights for contextual tool recommendation."""

    __tablename__ = "tool_recommendation_weights"

    tool_name: Mapped[str] = mapped_column(String(256), primary_key=True)
    feature_key: Mapped[str] = mapped_column(String(8), primary_key=True)
    weight: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    updates: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default="CURRENT_TIMESTAMP",
    )


class OnlineLearningControl(Base):
    """Shared switch for pausing tool ranker and guidance evolution."""

    __tablename__ = "online_learning_controls"

    control_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class ToolGuidance(Base):
    """Cross-team evolving MCP/tool usage guidance and compact outcome counts."""

    __tablename__ = "tool_guidance"

    provider: Mapped[str] = mapped_column(String(128), primary_key=True)
    tool_name: Mapped[str] = mapped_column(String(256), primary_key=True)
    guidance: Mapped[str] = mapped_column(String(2000), nullable=False, default="")
    stats: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    observations: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    useful: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    not_useful: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    failures: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default="CURRENT_TIMESTAMP",
        onupdate=func.now(),
    )
