-- 009: materialised per-account balance cache (spec Day 4).
--
-- Additive. The ledger stays the source of truth; this table is a cache that
-- ledger_service.post_transaction updates INSIDE the posting transaction (under
-- the account row locks), and that reconciliation verifies against the ledger.
-- Existing history is backfilled with a read-only aggregate over POSTED
-- journals. Run during a quiet period: postings made while the backfill runs
-- would be double counted (the runner executes it in one transaction, so on a
-- running system apply it before deploying the new application version).
--
-- Rollback: DROP TABLE balance_snapshots;   (cache only)

BEGIN;

CREATE TABLE IF NOT EXISTS balance_snapshots (
    account_id          BIGINT PRIMARY KEY REFERENCES financial_accounts(id),
    currency            CHAR(3)       NOT NULL,
    total_debits        NUMERIC(19,4) NOT NULL DEFAULT 0 CHECK (total_debits  >= 0),
    total_credits       NUMERIC(19,4) NOT NULL DEFAULT 0 CHECK (total_credits >= 0),
    entry_count         BIGINT        NOT NULL DEFAULT 0,
    last_chain_position BIGINT        NOT NULL DEFAULT 0,
    updated_at          TIMESTAMPTZ   NOT NULL DEFAULT NOW()
);

INSERT INTO balance_snapshots
    (account_id, currency, total_debits, total_credits,
     entry_count, last_chain_position)
SELECT
    le.account_id,
    MAX(le.currency),
    COALESCE(SUM(le.amount) FILTER (WHERE le.entry_type = 'DEBIT'),  0),
    COALESCE(SUM(le.amount) FILTER (WHERE le.entry_type = 'CREDIT'), 0),
    COUNT(*),
    MAX(le.chain_position)
FROM ledger_entries le
JOIN journal_transactions jt ON jt.journal_id = le.journal_id
WHERE jt.status = 'POSTED'
GROUP BY le.account_id
ON CONFLICT (account_id) DO NOTHING;

COMMIT;
