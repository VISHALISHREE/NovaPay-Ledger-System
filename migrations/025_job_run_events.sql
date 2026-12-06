-- 025: append-only audit trail for operator actions on scheduled jobs (follow-up to Stage 5, ADR-008).
--
-- Every explicit operator retry (`scripts/scheduler.py retry JOB --date D --operator NAME [--reason TEXT]`) writes ONE row
-- here in the SAME transaction that takes the failed run over, so a retry cannot exist without its audit record and an
-- audit record cannot exist for a retry that did not happen. A row is associated with the exact job_name, run_date and the
-- attempt number the retry started (job_runs.attempts after the takeover), and keeps the operator, the optional reason
-- and a copy of the failure it replaced (previous_status / previous_attempts / previous_error), so the original failure
-- detail survives even after job_runs.error is cleared by a later success or overwritten by another failure.
--
-- Reason policy: optional. A blank or missing reason is stored as NULL (the retry is still audited, with the operator
-- and the previous failure). A reason longer than 1000 characters is rejected by the application, not truncated.
--
-- Append-only: UPDATE and DELETE are rejected by a trigger, like the ledger. event rows are never edited or removed.
-- This table is operational bookkeeping: it is not part of the ledger, hash chain or any financial figure, and nothing
-- here reads or changes ledger_entries / journal_transactions.
--
-- Idempotent: CREATE TABLE IF NOT EXISTS, CREATE OR REPLACE FUNCTION, guarded trigger creation.
--
-- Rollback (removes only the audit trail, no financial data; do this only if you accept losing the audit rows):
--   DROP TABLE IF EXISTS job_run_events;
--   DROP FUNCTION IF EXISTS prevent_job_run_event_mutation();

CREATE TABLE IF NOT EXISTS job_run_events (
    id                BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    job_name          VARCHAR(50)  NOT NULL,
    run_date          DATE         NOT NULL,
    attempt           INTEGER      NOT NULL CHECK (attempt >= 2),
    event_type        VARCHAR(20)  NOT NULL CHECK (event_type IN ('OPERATOR_RETRY')),
    operator          VARCHAR(100) NOT NULL CHECK (btrim(operator) <> ''),
    reason            TEXT         CHECK (reason IS NULL OR (btrim(reason) <> '' AND length(reason) <= 1000)),
    previous_status   VARCHAR(10)  NOT NULL,
    previous_attempts INTEGER      NOT NULL,
    previous_error    TEXT,
    created_at        TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    CONSTRAINT fk_job_run_events_run FOREIGN KEY (job_name, run_date) REFERENCES job_runs (job_name, run_date),
    CONSTRAINT uq_job_run_events_attempt UNIQUE (job_name, run_date, attempt, event_type)
);

CREATE INDEX IF NOT EXISTS idx_job_run_events_run ON job_run_events (job_name, run_date, id);

COMMENT ON TABLE job_run_events IS 'Append-only audit of operator retries of scheduled jobs (who, why, which attempt, what failure it replaced). See ADR-008.';

CREATE OR REPLACE FUNCTION prevent_job_run_event_mutation() RETURNS trigger LANGUAGE plpgsql AS $fn$
BEGIN
    RAISE EXCEPTION 'job_run_events is append-only. UPDATE and DELETE operations are prohibited.';
END;
$fn$;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_trigger WHERE tgname = 'prevent_job_run_event_update'
                   AND tgrelid = 'job_run_events'::regclass) THEN
        CREATE TRIGGER prevent_job_run_event_update BEFORE UPDATE ON job_run_events
            FOR EACH ROW EXECUTE FUNCTION prevent_job_run_event_mutation();
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_trigger WHERE tgname = 'prevent_job_run_event_delete'
                   AND tgrelid = 'job_run_events'::regclass) THEN
        CREATE TRIGGER prevent_job_run_event_delete BEFORE DELETE ON job_run_events
            FOR EACH ROW EXECUTE FUNCTION prevent_job_run_event_mutation();
    END IF;
END $$;
