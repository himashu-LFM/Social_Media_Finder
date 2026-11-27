-- Job heartbeat for ownership-aware reaping. Run after 006_add_job_cost.sql.
-- The owning worker stamps heartbeat_at on a timer; reaping only fails jobs whose
-- heartbeat has gone stale, so a run still alive elsewhere is left alone.

BEGIN;

ALTER TABLE job ADD COLUMN IF NOT EXISTS heartbeat_at TIMESTAMPTZ;

COMMIT;
