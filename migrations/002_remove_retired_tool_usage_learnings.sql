-- One-time cleanup after the dedicated MCP/tool guidance learner replaces
-- approved tool-procedure entries in the generic learning table.
DELETE FROM agent_memories
WHERE memory_type = 'knowledge'
  AND context_type = 'tool_usage';
