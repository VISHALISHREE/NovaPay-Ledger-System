-- 021: read-only derived entry-level status (spec A2.3, ADR-008 Decision 2).
--
-- ledger_entries is immutable and hash-chained, so it cannot carry a mutable PENDING/POSTED/REVERSED
-- column. This view exposes every ledger_entries column plus a derived `status`:
--   REVERSED  when a POSTED journal of type REVERSAL references the entry's journal (reference_id);
--   POSTED    otherwise (entries are only ever written when their journal posts).
-- PENDING is never produced: it cannot be observed, because entries do not exist before posting.
--
-- Deliberately NOT treated as REVERSED: refunds, partial refunds and chargebacks. They also set
-- journal_transactions.reference_id, but they return part of (or all of) the money through a
-- different transaction type and do not reverse the original journal; only a REVERSAL journal does.
-- A REVERSAL journal's own entries are POSTED (a reversal cannot be reversed).
--
-- No data is changed: ledger_entries, journal_transactions, hashes, chain positions and triggers are
-- untouched, and the view has no write path (it is not auto-updatable because of the CASE/EXISTS).
-- No new index: the lookup is served by the existing unique partial index
-- uq_one_posted_reversal_per_original ON journal_transactions (reference_id)
-- WHERE transaction_type = 'REVERSAL' AND status = 'POSTED' (see the index analysis in ADR-008).
--
-- Limitation: `le.*` is expanded when the view is created. A column added to ledger_entries by a
-- later migration will not appear in the view until the view is recreated.
--
-- Idempotent: CREATE OR REPLACE VIEW. Safe to re-run.
-- Rollback (safe; removes only a read-only view, no financial data): DROP VIEW IF EXISTS ledger_entries_with_status;

CREATE OR REPLACE VIEW ledger_entries_with_status AS
SELECT le.*,
       CASE WHEN EXISTS (
                SELECT 1
                FROM journal_transactions rv
                WHERE rv.reference_id = le.journal_id
                  AND rv.transaction_type = 'REVERSAL'
                  AND rv.status = 'POSTED')
            THEN 'REVERSED'
            ELSE 'POSTED'
       END::varchar(20) AS status
FROM ledger_entries le;
