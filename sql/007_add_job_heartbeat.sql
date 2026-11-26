-- ============================================================================
--  Curator AI — job heartbeat (ownership-aware reaping)
--  Run in pgAdmin after 006_add_job_cost.sql.
--
--  Why: reap_orphaned_jobs() used to fail EVERY non-terminal job at startup,
--  assuming the owning process was gone. With a shared database (a redeploy that
--  briefly runs two containers, or a developer's localhost pointed at the same
--  DB), that wrongly stamped "Interrupted by a server restart" on a job that was
--  still running on another worker — which then completed anyway, leaving a
--  COMPLETED run carrying a false restart error.
--
--  The owning worker now writes `heartbeat_at` on a timer while a run executes.
--  Reaping only fails jobs whose heartbeat has gone stale (owner truly gone), so
--  a live run elsewhere is left alone.
-- ============================================================================

BEGIN;

ALTER TABLE job ADD COLUMN IF NOT EXISTS heartbeat_at TIMESTAMPTZ;

COMMIT;
