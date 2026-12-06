-- 024: job_runs, the claim/run/retry register for scheduled operational jobs (ADR-008 Decision 3, Stage 4).
--
-- One row per (job_name, run_date) where run_date is the UTC calendar date of the scheduled slot. The UNIQUE
-- constraint is the duplicate-execution guard: a worker must win the insert (or take over a FAILED / stale RUNNING
-- row under a row lock) before it runs the job, so two scheduler containers can never both run the same job for
-- the same date. Ledger-level idempotency (for example the FX handler's once-per-date guard) remains a second,
-- independent backstop.
--
--   RUNNING   claimed; heartbeat_at is refreshed by long jobs. A RUNNING row whose heartbeat is older than the stale
--             threshold is presumed dead and may be taken over (attempts + 1).
--   SUCCEEDED terminal. Never re-run for that date.
--   FAILED    next_retry_at says when the next attempt may start (exponential backoff); once attempts reach the
--             configured maximum the row stays FAILED and needs operator attention.
--
-- mode: REPORT_ONLY (compute and record, post nothing) or LIVE. The default is REPORT_ONLY. No job in this
-- migration is scheduled and nothing is posted by it.
--
-- Additive: a new table only. No ledger_entries / journal_transactions row, hash or chain position is touched.
-- Idempotent: CREATE TABLE IF NOT EXISTS.
--
-- Rollback (safe; operational bookkeeping only, no financial data): DROP TABLE IF EXISTS job_runs;

CREATE TABLE IF NOT EXISTS job_runs (
    id           BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    job_name     VARCHAR(50)  NOT NULL,
    run_date     DATE         NOT NULL,
    status       VARCHAR(10)  NOT NULL CHECK (status IN ('RUNNING', 'SUCCEEDED', 'FAILED')),
    mode         VARCHAR(12)  NOT NULL DEFAULT 'REPORT_ONLY' CHECK (mode IN ('REPORT_ONLY', 'LIVE')),
    attempts     INTEGER      NOT NULL DEFAULT 1 CHECK (attempts >= 1),
    claimed_by   VARCHAR(100),
    started_at   TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    heartbeat_at TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    finished_at  TIMESTAMPTZ,
    next_retry_at TIMESTAMPTZ,
    error        TEXT,
    result       JSONB,
    CONSTRAINT uq_job_runs_job_date UNIQUE (job_name, run_date),
    CONSTRAINT job_runs_finished_matches_status CHECK ((status = 'RUNNING') = (finished_at IS NULL)),
    CONSTRAINT job_runs_retry_only_when_failed CHECK (next_retry_at IS NULL OR status = 'FAILED')
);

COMMENT ON TABLE job_runs IS 'Claim/run/retry register for scheduled jobs; UNIQUE(job_name, run_date) prevents duplicate execution. See ADR-008.';
