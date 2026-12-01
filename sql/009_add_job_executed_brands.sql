-- Curator AI — executed-brand count per run (for the "Total Search Volume" card).
-- Run in pgAdmin after 008_create_report_log.sql.
--
-- Stores, per run, the brands that genuinely executed (a result row with any
-- "<Platform> Status" past the "Not Checked" seed) — not the uploaded total, which
-- over-counts stalled/cancelled runs. The app writes it at checkpoint and finalize.

BEGIN;

ALTER TABLE job ADD COLUMN IF NOT EXISTS executed_brands INTEGER;

-- One-time backfill from the stored `rows` JSONB (the heavy scan we precompute
-- away) for runs that predate this column. Runs with no rows stay NULL, ignored.
UPDATE job j
SET executed_brands = pc.processed
FROM (
    SELECT job.id,
           (
               SELECT COUNT(*)
               FROM jsonb_array_elements(COALESCE(job.rows, '[]'::jsonb)) AS r
               WHERE EXISTS (
                   SELECT 1
                   FROM jsonb_each_text(r.value) AS kv
                   WHERE kv.key LIKE '% Status'
                     AND kv.value NOT IN ('Not Checked', '')
               )
           ) AS processed
    FROM job
    WHERE job.executed_brands IS NULL
      AND job.rows IS NOT NULL
) AS pc
WHERE j.id = pc.id;

COMMIT;
