"""SQLAlchemy ORM models for PostgreSQL persistence."""

from datetime import datetime, timezone
from uuid import uuid4

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    BigInteger,
    Boolean,
    Column,
    DateTime,
    Float,
    Index,
    Integer,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.ext.declarative import declarative_base

Base = declarative_base()


class TokenRateLimitRecord(Base):
    """Token rate limit records for sliding window calculation."""

    __tablename__ = "token_rate_limit_records"

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    created_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default="CURRENT_TIMESTAMP",
        index=True,
    )
    input_tokens = Column(Integer, nullable=False)


class QueryAuditLogRecord(Base):
    """Complete audit trail of query executions."""

    __tablename__ = "query_audit_log_records"

    query_id = Column(UUID(as_uuid=True), primary_key=True)
    created_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default="CURRENT_TIMESTAMP",
        index=True,
    )
    question = Column(String, nullable=False)
    response = Column(String)
    metadata_json = Column(
        JSONB
    )  # includes llm_requests, tool_calls, verifications, cache tokens
    total_latency_ms = Column(Float)
    email = Column(String(256))


class SchemaFileChecksum(Base):
    """Track checksums of schema files to avoid redundant memory population."""

    __tablename__ = "schema_file_checksums"

    id = Column(Integer, primary_key=True, autoincrement=True)
    database_key = Column(String(256), nullable=False)  # e.g., 'ad_model'
    file_type = Column(String(50), nullable=False)  # 'ddl', 'playbook', 'description'
    file_path = Column(String, nullable=False)  # Full path to file
    checksum = Column(String(64), nullable=False)  # SHA256 hex
    last_loaded = Column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc)
    )

    __table_args__ = (
        Index("idx_schema_file_checksums_db", "database_key"),
        UniqueConstraint("database_key", "file_type", name="uq_db_file_type"),
    )


class AgentMemory(Base):
    """Agent memories with a query embedding for semantic search."""

    __tablename__ = "agent_memories"

    memory_id = Column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    database_key = Column(String(256), nullable=False)
    memory_type = Column(String(10), nullable=False)
    context_type = Column(String(50), nullable=False, default="general")
    embedding_query = Column(Vector(1024), nullable=True)  # General query semantics
    question = Column(String)
    tool_name = Column(String(256))
    args_json = Column(JSONB)
    content = Column(String)
    success = Column(Boolean)
    metadata_json = Column(JSONB)
    created_at = Column(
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

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    query_id = Column(String(36), nullable=False, index=True)
    rating = Column(Boolean, nullable=False)  # True = thumbs up, False = thumbs down
    email = Column(String(256), nullable=True)
    created_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default="CURRENT_TIMESTAMP",
    )


class AsyncJobRecord(Base):
    """Durable state for Playground and learning refinement jobs."""

    __tablename__ = "async_job_records"

    job_id = Column(UUID(as_uuid=True), primary_key=True)
    job_type = Column(String(64), nullable=False)
    fingerprint = Column(String(64), nullable=False)
    status = Column(String(16), nullable=False, index=True)
    payload = Column(JSONB, nullable=False)
    events = Column(JSONB, nullable=False, default=list)
    sequence = Column(Integer, nullable=False, default=0)
    result = Column(JSONB)
    error = Column(String)
    control_action = Column(String(24))
    attempts = Column(Integer, nullable=False, default=0)
    lease_owner = Column(String(36))
    lease_expires_at = Column(DateTime(timezone=True), index=True)
    created_at = Column(
        DateTime(timezone=True), nullable=False, server_default="CURRENT_TIMESTAMP"
    )
    updated_at = Column(
        DateTime(timezone=True), nullable=False, server_default="CURRENT_TIMESTAMP"
    )
    finished_at = Column(DateTime(timezone=True))


class PlaygroundConversationRecord(Base):
    """Shareable Playground transcript snapshots, keyed by an unguessable UUID."""

    __tablename__ = "playground_conversations"

    conversation_id = Column(UUID(as_uuid=True), primary_key=True)
    messages = Column(JSONB, nullable=False, default=list)
    # AES-256-GCM encrypted secret clipboard retained for the conversation lifecycle only;
    # never returned in API responses or audit logs.
    secret_clipboard_blob = Column(String, nullable=True)
    created_at = Column(
        DateTime(timezone=True), nullable=False, server_default="CURRENT_TIMESTAMP"
    )
    updated_at = Column(
        DateTime(timezone=True), nullable=False, server_default="CURRENT_TIMESTAMP"
    )
    expires_at = Column(DateTime(timezone=True), nullable=False, index=True)


class ToolRecommendationWeight(Base):
    """Sparse online weights for contextual tool recommendation."""

    __tablename__ = "tool_recommendation_weights"

    tool_name = Column(String(256), primary_key=True)
    feature_key = Column(String(8), primary_key=True)
    weight = Column(Float, nullable=False, default=0.0)
    updates = Column(BigInteger, nullable=False, default=0)
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default="CURRENT_TIMESTAMP",
    )


class OnlineLearningControl(Base):
    """Shared switch for pausing tool ranker and guidance evolution."""

    __tablename__ = "online_learning_controls"

    control_key = Column(String(64), primary_key=True)
    enabled = Column(Boolean, nullable=False, default=True)
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class ToolGuidance(Base):
    """Cross-team evolving MCP/tool usage guidance and compact outcome counts."""

    __tablename__ = "tool_guidance"

    provider = Column(String(128), primary_key=True)
    tool_name = Column(String(256), primary_key=True)
    guidance = Column(String(2000), nullable=False, default="")
    stats = Column(JSONB, nullable=False, default=dict)
    observations = Column(BigInteger, nullable=False, default=0)
    useful = Column(BigInteger, nullable=False, default=0)
    not_useful = Column(BigInteger, nullable=False, default=0)
    failures = Column(BigInteger, nullable=False, default=0)
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default="CURRENT_TIMESTAMP",
        onupdate=func.now(),
    )
