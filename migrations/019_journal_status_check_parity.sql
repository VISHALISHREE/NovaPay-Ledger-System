-- 019: schema-drift fix - journal_transactions.status CHECK constraint.
--
-- The legacy databases (novapay, novapay_test) carry
--   journal_transactions_status_check CHECK (status IN ('DRAFT','POSTED','REVERSED'))
-- but migrations 001-018 never created it, so a database built purely from the
-- migrations (found by the Stage 8 clean-database test) lacked the guard.
--
-- NOT VALID then VALIDATE, in ONE transaction (this file is deliberately NOT a no-transaction
-- migration: it contains a DO block). The ADD CONSTRAINT lock is therefore held while VALIDATE scans
-- journal_transactions, i.e. this is a short exclusive window proportional to that table, NOT an online
-- change. For a very large journal table split it: ADD ... NOT VALID in one file, VALIDATE in the next
-- (VALIDATE alone takes only SHARE UPDATE EXCLUSIVE). Idempotent: a no-op where the constraint exists.
--
-- Rollback: ALTER TABLE journal_transactions DROP CONSTRAINT journal_transactions_status_check;
--           (safe; removes only a validity guard, no financial data.)

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint
                   WHERE conname = 'journal_transactions_status_check'
                     AND conrelid = 'journal_transactions'::regclass) THEN
        SET lock_timeout = '5s';
        ALTER TABLE journal_transactions
            ADD CONSTRAINT journal_transactions_status_check
            CHECK (status IN ('DRAFT', 'POSTED', 'REVERSED')) NOT VALID;
    END IF;
END $$;

ALTER TABLE journal_transactions VALIDATE CONSTRAINT journal_transactions_status_check;
