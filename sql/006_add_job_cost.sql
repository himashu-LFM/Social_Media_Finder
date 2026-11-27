-- Per-run cost tracking. Run after 005_add_job_timing.sql.
-- cost_summary: per-resource breakdown (JSONB); total_cost_usd: grand total for
-- cheap aggregation/sorting. Both written at finalize.

BEGIN;

ALTER TABLE job ADD COLUMN IF NOT EXISTS cost_summary   JSONB;
ALTER TABLE job ADD COLUMN IF NOT EXISTS total_cost_usd DOUBLE PRECISION;

COMMIT;
