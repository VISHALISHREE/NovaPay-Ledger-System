-- 022: persisted failure classification on idempotency_keys (ADR-008 Decision 1, spec A4.1 FAILED vs REJECTED).
--
-- failure_class: 'REJECTED' = the system understood the request and refused it by rule (HTTP 4xx);
--                'FAILED'   = it could not complete a valid request (HTTP 5xx or any non-4xx outcome).
-- NULL unless status = 'FAILED' (enforced by the check constraint below), so a row that is retried
-- (PROCESSING) or succeeds (COMPLETED) must have it cleared; the application does this.
--
-- failure_class_backfilled: TRUE only for rows classified by THIS migration from the stored response_status.
-- That is EVIDENCE, not proof: a historical 4xx tells us how the request ended, not why, and the mapping of
-- errors to status codes may have differed when the row was written. Rows whose response_status is NULL stay
-- NULL (unclassified). New rows written by the application have failure_class_backfilled = FALSE.
--
-- Scope: bookkeeping table only. No ledger_entries / journal_transactions row, hash or chain position is read
-- or changed; response_status, response_body and every other existing column are untouched.
--
-- Idempotent: ADD COLUMN IF NOT EXISTS, constraint guarded, backfill only touches rows still NULL.
-- One transaction: ADD COLUMN is catalog-only; the backfill updates idempotency_keys only (short, proportional to FAILED rows).
--
-- Rollback (safe; bookkeeping metadata only):
--   ALTER TABLE idempotency_keys DROP CONSTRAINT IF EXISTS idempotency_keys_backfill_flag_check,
--                                DROP CONSTRAINT IF EXISTS idempotency_keys_failure_class_check;
--   ALTER TABLE idempotency_keys DROP COLUMN IF EXISTS failure_class_backfilled, DROP COLUMN IF EXISTS failure_class;

ALTER TABLE idempotency_keys ADD COLUMN IF NOT EXISTS failure_class VARCHAR(10);
ALTER TABLE idempotency_keys ADD COLUMN IF NOT EXISTS failure_class_backfilled BOOLEAN NOT NULL DEFAULT FALSE;

COMMENT ON COLUMN idempotency_keys.failure_class IS
    'REJECTED (4xx, refused by rule) or FAILED (5xx/other); NULL unless status = FAILED. See ADR-008.';
COMMENT ON COLUMN idempotency_keys.failure_class_backfilled IS
    'TRUE = classified by migration 022 from the stored response_status (evidence, not proof of the original outcome).';

UPDATE idempotency_keys
SET failure_class = CASE WHEN response_status BETWEEN 400 AND 499 THEN 'REJECTED' ELSE 'FAILED' END,
    failure_class_backfilled = TRUE
WHERE status = 'FAILED' AND failure_class IS NULL AND response_status IS NOT NULL;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint
                   WHERE conname = 'idempotency_keys_failure_class_check'
                     AND conrelid = 'idempotency_keys'::regclass) THEN
        ALTER TABLE idempotency_keys
            ADD CONSTRAINT idempotency_keys_failure_class_check
            CHECK (failure_class IS NULL
                   OR (status = 'FAILED' AND failure_class IN ('REJECTED', 'FAILED')))
            ,
            ADD CONSTRAINT idempotency_keys_backfill_flag_check
            CHECK (NOT failure_class_backfilled OR failure_class IS NOT NULL);
    END IF;
END $$;
