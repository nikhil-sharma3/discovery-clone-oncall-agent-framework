-- Creates the "agent-rw" role with read/insert/update access on the `agent` database.
-- No DELETE, no ALTER (ALTER requires ownership, which we are not granting).
-- Run while connected to the `agent` database, e.g.:
--   psql -U postgres -d agent -f scripts/create_agent_rw_role.sql

-- Create the role
CREATE ROLE "agent-rw" WITH LOGIN PASSWORD 'agent-rw';

-- Allow connecting to the database
GRANT CONNECT ON DATABASE agent TO "agent-rw";

-- Allow using the schema
GRANT USAGE ON SCHEMA public TO "agent-rw";

-- Grant read/insert/update on all existing tables
GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA public TO "agent-rw";

-- Grant usage on sequences (needed for SERIAL/IDENTITY columns on INSERT)
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO "agent-rw";

-- Apply same grants automatically to future tables/sequences
ALTER DEFAULT PRIVILEGES IN SCHEMA public
  GRANT SELECT, INSERT, UPDATE ON TABLES TO "agent-rw";

ALTER DEFAULT PRIVILEGES IN SCHEMA public
  GRANT USAGE, SELECT ON SEQUENCES TO "agent-rw";


GRANT DELETE ON agent_memories TO agent-rw;

GRANT DELETE ON token_rate_limit_records TO agent-rw;

ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT DELETE ON TABLES TO agent-rw;
