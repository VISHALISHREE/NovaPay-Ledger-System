BEGIN;

CREATE TABLE ledger_entries (
    entry_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),

    journal_id UUID NOT NULL
        REFERENCES journal_transactions(journal_id),

account_id BIGINT NOT NULL
    REFERENCES financial_accounts(id),

    entry_type VARCHAR(10) NOT NULL
        CHECK (entry_type IN ('DEBIT', 'CREDIT')),

    amount NUMERIC(19,4) NOT NULL
        CHECK (amount > 0),

    currency CHAR(3) NOT NULL,

    effective_date TIMESTAMPTZ NOT NULL,

    posted_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    created_by VARCHAR(100) NOT NULL,

    reference_type VARCHAR(50),

    reference_id UUID,

    narrative TEXT,

    hash CHAR(64),

    previous_hash CHAR(64),

    metadata JSONB NOT NULL DEFAULT '{}'::JSONB,

    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Indexes for faster queries
CREATE INDEX idx_ledger_journal_id
ON ledger_entries(journal_id);

CREATE INDEX idx_ledger_account_id
ON ledger_entries(account_id);

CREATE INDEX idx_ledger_effective_date
ON ledger_entries(effective_date);

CREATE INDEX idx_ledger_currency
ON ledger_entries(currency);

COMMIT;
