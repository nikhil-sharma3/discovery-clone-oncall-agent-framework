-- PostgreSQL Schema for Core On-call Agent
-- Required extensions
CREATE EXTENSION IF NOT EXISTS "uuid-ossp";
CREATE EXTENSION IF NOT EXISTS "vector";

-- Token rate limit records for sliding window calculation
CREATE TABLE IF NOT EXISTS token_rate_limit_records (
    id BIGSERIAL PRIMARY KEY,
    input_tokens INTEGER NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- Complete audit trail of query executions
CREATE TABLE IF NOT EXISTS query_audit_log_records (
    query_id UUID PRIMARY KEY,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    question TEXT NOT NULL,
    response TEXT,
    metadata_json JSONB,  -- includes llm_requests, tool_calls, verifications, cache tokens
    total_latency_ms FLOAT,
    email VARCHAR(256)
);
CREATE INDEX IF NOT EXISTS idx_audit_log_created_at ON query_audit_log_records(created_at);

-- Agent memories with a query embedding for semantic search (partitioned by database)
CREATE TABLE IF NOT EXISTS agent_memories (
    memory_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    database_key VARCHAR(256) NOT NULL,
    memory_type VARCHAR(10) NOT NULL,
    context_type VARCHAR(50) NOT NULL DEFAULT 'general',
    embedding_query vector(1024),
    question TEXT,
    tool_name VARCHAR(256),
    args_json JSONB,
    content TEXT,
    success BOOLEAN,
    metadata_json JSONB,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_agent_memory_database ON agent_memories(database_key);
CREATE INDEX IF NOT EXISTS idx_agent_memory_type ON agent_memories(memory_type);
CREATE INDEX IF NOT EXISTS idx_agent_memory_embedding_query ON agent_memories
  USING hnsw (embedding_query vector_cosine_ops);
CREATE INDEX IF NOT EXISTS idx_agent_memory_tool_lookup ON agent_memories(database_key, tool_name)
  WHERE memory_type = 'tool' AND success = true;
CREATE INDEX IF NOT EXISTS idx_agent_memory_text_lookup ON agent_memories(database_key, context_type)
  WHERE memory_type = 'text';
CREATE INDEX IF NOT EXISTS idx_agent_memory_knowledge_status ON agent_memories(
  database_key, (metadata_json->>'status'), created_at DESC
) WHERE memory_type = 'knowledge';
CREATE INDEX IF NOT EXISTS idx_agent_memory_knowledge_graph ON agent_memories
  USING gin (metadata_json jsonb_path_ops)
  WHERE memory_type = 'knowledge';
CREATE INDEX IF NOT EXISTS idx_agent_memory_knowledge_search_text ON agent_memories
  USING gin (to_tsvector(
    'simple',
    coalesce(question, '') || ' ' || coalesce(content, '') || ' ' || coalesce(metadata_json->>'when_to_use', '')
  ))
  WHERE memory_type = 'knowledge';

-- File checksums for tracking schema/playbook/description changes
CREATE TABLE IF NOT EXISTS schema_file_checksums (
    id SERIAL PRIMARY KEY,
    database_key VARCHAR(256) NOT NULL,
    file_type VARCHAR(50) NOT NULL,  -- 'ddl', 'playbook', 'description'
    file_path TEXT NOT NULL,
    checksum VARCHAR(64) NOT NULL,  -- SHA256 hex
    last_loaded TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(database_key, file_type)
);
CREATE INDEX IF NOT EXISTS idx_schema_file_checksums_db ON schema_file_checksums(database_key);

-- Version ledger for transactional, one-time database migrations.
CREATE TABLE IF NOT EXISTS schema_migrations (
    version VARCHAR(128) PRIMARY KEY,
    description TEXT NOT NULL,
    applied_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- User feedback on query responses
CREATE TABLE IF NOT EXISTS query_feedback (
    id BIGSERIAL PRIMARY KEY,
    query_id VARCHAR(36) NOT NULL,
    rating BOOLEAN NOT NULL,  -- TRUE = thumbs up, FALSE = thumbs down
    email VARCHAR(256),
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_feedback_query_id ON query_feedback(query_id);

-- Durable async Playground and learning-refinement work. Payloads expire with
-- completed job records so pod replacement does not lose active investigations.
CREATE TABLE IF NOT EXISTS async_job_records (
    job_id UUID PRIMARY KEY,
    job_type VARCHAR(64) NOT NULL,
    fingerprint VARCHAR(64) NOT NULL,
    status VARCHAR(16) NOT NULL,
    payload JSONB NOT NULL,
    events JSONB NOT NULL DEFAULT '[]'::jsonb,
    sequence INTEGER NOT NULL DEFAULT 0,
    result JSONB,
    error TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    lease_owner VARCHAR(36),
    lease_expires_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    finished_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_async_jobs_claim ON async_job_records(status, lease_expires_at, created_at);
CREATE INDEX IF NOT EXISTS idx_async_jobs_expiry ON async_job_records(finished_at);

-- Shareable Playground conversations expire after the configured retention window.
CREATE TABLE IF NOT EXISTS playground_conversations (
    conversation_id UUID PRIMARY KEY,
    messages JSONB NOT NULL DEFAULT '[]'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    expires_at TIMESTAMPTZ NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_playground_conversations_expiry ON playground_conversations(expires_at);

-- Sparse, privacy-preserving online learning weights for next-tool suggestions.
CREATE TABLE IF NOT EXISTS tool_recommendation_weights (
    tool_name VARCHAR(256) NOT NULL,
    feature_key VARCHAR(8) NOT NULL,
    weight DOUBLE PRECISION NOT NULL DEFAULT 0,
    updates BIGINT NOT NULL DEFAULT 0,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (tool_name, feature_key)
);

-- One shared switch lets the workbench pause tool ranker and guidance evolution
-- across all service pods without disabling use of existing learned state.
CREATE TABLE IF NOT EXISTS online_learning_controls (
    control_key VARCHAR(64) PRIMARY KEY,
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

INSERT INTO online_learning_controls (control_key, enabled)
VALUES ('tool_evolution', TRUE)
ON CONFLICT (control_key) DO NOTHING;

INSERT INTO online_learning_controls (control_key, enabled)
VALUES ('historical_prefill', TRUE)
ON CONFLICT (control_key) DO NOTHING;

-- Cross-team evolving procedural guidance per MCP/tool, kept separate from
-- domain learning proposals and next-tool ranking weights.
CREATE TABLE IF NOT EXISTS tool_guidance (
    provider VARCHAR(128) NOT NULL,
    tool_name VARCHAR(256) NOT NULL,
    guidance VARCHAR(2000) NOT NULL DEFAULT '',
    stats JSONB NOT NULL DEFAULT '{}'::jsonb,
    observations BIGINT NOT NULL DEFAULT 0,
    useful BIGINT NOT NULL DEFAULT 0,
    not_useful BIGINT NOT NULL DEFAULT 0,
    failures BIGINT NOT NULL DEFAULT 0,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (provider, tool_name)
);
