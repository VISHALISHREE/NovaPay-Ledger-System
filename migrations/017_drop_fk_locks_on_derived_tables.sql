-- 017: remove foreign keys from DERIVED tables that caused lock contention.
--
-- Found by the Stage 8 stress test (concurrent snapshot creation while posting):
-- every row inserted into balance_snapshot_lines / ledger_entries_archive made
-- PostgreSQL run `SELECT 1 FROM financial_accounts ... FOR KEY SHARE` (the FK
-- check). That conflicts with the `FOR UPDATE` account locks every posting takes,
-- so a snapshot or an archive copy (millions of rows in production) could block
-- posting and, with unordered inserts, DEADLOCK it (observed: DeadlockDetected,
-- surfaced as HTTP 500).
--
-- These tables are copies of ledger data, not sources of truth. Their integrity
-- is guaranteed by construction and checked after the fact (snapshot verify;
-- archive verify = full-row equality with the hot table, both directions).
-- Referential integrity remains enforced on the authoritative tables
-- (ledger_entries -> journal_transactions, financial_accounts).
--
-- Dropped:  balance_snapshot_lines.account_id -> financial_accounts
--           ledger_entries_archive.account_id -> financial_accounts
--           ledger_entries_archive.journal_id -> journal_transactions
-- Kept:     balance_snapshot_lines.snapshot_id -> balance_snapshot_sets
--           (locks only the snapshot's own header row, never accounts)
--
-- Rollback (restores the constraints; takes the same locks again):
--   ALTER TABLE balance_snapshot_lines ADD CONSTRAINT balance_snapshot_lines_account_id_fkey
--       FOREIGN KEY (account_id) REFERENCES financial_accounts(id) NOT VALID;
--   ALTER TABLE balance_snapshot_lines VALIDATE CONSTRAINT balance_snapshot_lines_account_id_fkey;
--   ALTER TABLE ledger_entries_archive ADD CONSTRAINT ledger_entries_archive_account_id_fkey
--       FOREIGN KEY (account_id) REFERENCES financial_accounts(id) NOT VALID;
--   ALTER TABLE ledger_entries_archive ADD CONSTRAINT ledger_entries_archive_journal_id_fkey
--       FOREIGN KEY (journal_id) REFERENCES journal_transactions(journal_id) NOT VALID;
--   (then VALIDATE CONSTRAINT each)

BEGIN;
SET LOCAL lock_timeout = '5s';

ALTER TABLE balance_snapshot_lines
    DROP CONSTRAINT IF EXISTS balance_snapshot_lines_account_id_fkey;
ALTER TABLE ledger_entries_archive
    DROP CONSTRAINT IF EXISTS ledger_entries_archive_account_id_fkey;
ALTER TABLE ledger_entries_archive
    DROP CONSTRAINT IF EXISTS ledger_entries_archive_journal_id_fkey;

COMMIT;
