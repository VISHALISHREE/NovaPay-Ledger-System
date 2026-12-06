-- 023: record whether a failed idempotency key is retryable, separately from its class (ADR-008, Stage 4).
--
-- Transient conflicts (HTTP 409 TXN_4091 "state changed while processing; retry") and 503s are not business-rule
-- refusals, so the application now classifies them FAILED, not REJECTED, and stores failure_retryable = TRUE.
-- failure_retryable is NULL unless failure_class is set (check constraint). Business-rule refusals are recorded
-- with failure_retryable = FALSE by the application.
--
-- Backfill (evidence only, rows flagged failure_class_backfilled = TRUE by migration 022): a stored error code of
-- TXN_4091 or TXN_5030 is re-labelled FAILED + retryable = TRUE. Other backfilled rows keep failure_retryable NULL
-- (unknown): the stored status code does not prove whether the original outcome was retryable. Rows written by the
-- application are never touched by this backfill.
--
-- Scope: idempotency_keys only. No ledger_entries / journal_transactions row, hash or chain position is read or changed.
-- Idempotent: ADD COLUMN IF NOT EXISTS, guarded constraint, backfill only touches rows that still differ.
--
-- Rollback (safe; bookkeeping metadata only):
--   ALTER TABLE idempotency_keys DROP CONSTRAINT IF EXISTS idempotency_keys_retryable_check;
--   ALTER TABLE idempotency_keys DROP COLUMN IF EXISTS failure_retryable;
--   (rows relabelled FAILED by the backfill keep that label after rollback; they stay marked failure_class_backfilled.)

ALTER TABLE idempotency_keys ADD COLUMN IF NOT EXISTS failure_retryable BOOLEAN;

COMMENT ON COLUMN idempotency_keys.failure_retryable IS
    'TRUE = the same request may succeed later unchanged (transient conflict / 503); NULL = unknown or not failed. See ADR-008.';

UPDATE idempotency_keys
SET failure_class = 'FAILED',
    failure_retryable = TRUE
WHERE failure_class_backfilled
  AND status = 'FAILED'
  AND response_body -> 'error' ->> 'code' IN ('TXN_4091', 'TXN_5030')
  AND (failure_class IS DISTINCT FROM 'FAILED' OR failure_retryable IS DISTINCT FROM TRUE);

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint
                   WHERE conname = 'idempotency_keys_retryable_check'
                     AND conrelid = 'idempotency_keys'::regclass) THEN
        ALTER TABLE idempotency_keys
            ADD CONSTRAINT idempotency_keys_retryable_check
            CHECK (failure_retryable IS NULL OR failure_class IS NOT NULL);
    END IF;
END $$;
