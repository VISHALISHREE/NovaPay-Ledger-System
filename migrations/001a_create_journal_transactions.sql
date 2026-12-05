-- 001a: journal_transactions (header row for every posted journal).
--
-- Reconciliation migration: this table already exists in live databases but
-- was never captured in a migration, so a clean clone could not be built.
-- Definition mirrors the live schema exactly. Idempotent.
--
-- Rollback: DROP TABLE journal_transactions;  (only valid on an empty DB;
-- never run against a database that contains ledger history)

BEGIN;

CREATE TABLE IF NOT EXISTS journal_transactions (
    journal_id       UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    transaction_type VARCHAR(50)  NOT NULL,
    idempotency_key  VARCHAR(255) NOT NULL UNIQUE,
    reference_id     UUID,
    description      TEXT,
    created_by       VARCHAR(100) NOT NULL,
    status           VARCHAR(20)  NOT NULL DEFAULT 'DRAFT',
    created_at       TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    posted_at        TIMESTAMPTZ
);

COMMIT;
