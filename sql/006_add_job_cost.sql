-- ============================================================================
--  Curator AI — per-run cost tracking
--  Run in pgAdmin after 005_add_job_timing.sql.
--
--  Why: each run spends money on three paid APIs (Serper credits, LLM tokens,
--  Apify results) and nothing was recorded. `cost_summary` stores the full
--  per-resource breakdown as JSONB (raw units + the dollar figure and the unit
--  prices applied at the time), computed when the run finishes. `total_cost_usd`
--  duplicates the grand total as a plain column so day/period aggregates and
--  sorting are cheap and don't have to dig through JSONB.
--
--  Dollars are frozen at finalize time: a run priced under the $50 Serper plan
--  keeps its $0.001/search rate even after the account moves to the $375 plan.
--  The raw units live in the same JSONB, so a deliberate re-price is still
--  possible later if ever needed.
-- ============================================================================

BEGIN;

ALTER TABLE job ADD COLUMN IF NOT EXISTS cost_summary   JSONB;
ALTER TABLE job ADD COLUMN IF NOT EXISTS total_cost_usd DOUBLE PRECISION;

COMMIT;

-- Quick check:
--   SELECT id, status, total_cost_usd,
--          cost_summary->'serper'->>'credits' AS serper_credits
--   FROM job WHERE cost_summary IS NOT NULL ORDER BY created_at DESC LIMIT 20;
