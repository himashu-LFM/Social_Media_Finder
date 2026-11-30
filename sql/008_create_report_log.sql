-- Monthly cost-report send log (two-phase lease). Run after 007_add_job_heartbeat.sql.
--
-- One row per month. A run first *claims* the month (claimed_at set, sent_at NULL),
-- then sets sent_at only after the email actually sends. This gives:
--   • no double-send  — a second run sees the claim and skips;
--   • no silent miss  — if the sender crashes between claim and send, the claim
--     (sent_at still NULL) goes stale and a later run can re-claim and retry.

BEGIN;

CREATE TABLE IF NOT EXISTS report_log (
    month      TEXT        PRIMARY KEY,   -- 'YYYY-MM' the report covers
    claimed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    sent_at    TIMESTAMPTZ,               -- NULL until the email actually sends
    recipients TEXT
);

COMMIT;
