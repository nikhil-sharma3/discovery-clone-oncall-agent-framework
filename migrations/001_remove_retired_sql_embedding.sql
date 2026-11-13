-- Optional legacy cleanup. Run explicitly after checking that this retired
-- embedding is no longer needed. Never run destructive migrations at startup.
DROP INDEX IF EXISTS idx_agent_memory_embedding_sql;
ALTER TABLE agent_memories DROP COLUMN IF EXISTS embedding_sql;
