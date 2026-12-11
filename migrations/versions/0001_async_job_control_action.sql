-- Store pause, resume, abort, and finalization state separately from query results.
ALTER TABLE async_job_records
    ADD COLUMN IF NOT EXISTS control_action VARCHAR(24);

-- Carry forward any query-control state written by the brief JSON-backed implementation.
UPDATE async_job_records
SET control_action = COALESCE(control_action, result->>'_core_control_action'),
    result = result - '_core_control_action'
WHERE jsonb_typeof(result) = 'object'
  AND result ? '_core_control_action';
