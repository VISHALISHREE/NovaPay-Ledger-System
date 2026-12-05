-- 010: reference data needed by transaction types 5-14 and 18-21.
--
-- Additive: new tables + one partial expression index on ledger_entries
-- (index creation does not modify rows, so the immutability triggers and hash
-- chain are unaffected). Loans, EMI schedules, accrued interest, campaign
-- usage and bill status are DERIVED from the immutable ledger rather than
-- stored in mutable tables.
--
-- Rollback:
--   DROP INDEX IF EXISTS idx_ledger_customer_account_meta;
--   DROP TABLE reward_points_ledger, campaigns, billers, merchants;

BEGIN;

CREATE TABLE IF NOT EXISTS merchants (
    merchant_id VARCHAR(40) PRIMARY KEY,
    name        VARCHAR(100) NOT NULL,
    mcc         CHAR(4)      NOT NULL,
    status      VARCHAR(12)  NOT NULL DEFAULT 'ACTIVE'
        CHECK (status IN ('ACTIVE', 'SUSPENDED', 'CLOSED')),
    created_at  TIMESTAMPTZ  NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS billers (
    biller_id       VARCHAR(40) PRIMARY KEY,
    name            VARCHAR(100) NOT NULL,
    status          VARCHAR(12)  NOT NULL DEFAULT 'ACTIVE'
        CHECK (status IN ('ACTIVE', 'SUSPENDED', 'CLOSED')),
    convenience_fee NUMERIC(19,4) NOT NULL DEFAULT 0 CHECK (convenience_fee >= 0),
    created_at      TIMESTAMPTZ  NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS campaigns (
    code          VARCHAR(40) PRIMARY KEY,
    kind          VARCHAR(10) NOT NULL CHECK (kind IN ('CASHBACK', 'PROMO')),
    status        VARCHAR(12) NOT NULL DEFAULT 'ACTIVE'
        CHECK (status IN ('ACTIVE', 'PAUSED', 'ENDED')),
    currency      CHAR(3)     NOT NULL DEFAULT 'INR',
    starts_at     TIMESTAMPTZ NOT NULL,
    ends_at       TIMESTAMPTZ NOT NULL,
    fixed_amount  NUMERIC(19,4) CHECK (fixed_amount > 0),
    per_user_cap  NUMERIC(19,4) CHECK (per_user_cap > 0),
    campaign_cap  NUMERIC(19,4) CHECK (campaign_cap > 0),
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CHECK (ends_at > starts_at)
);

-- Append-only points ledger: balance = SUM(points).
CREATE TABLE IF NOT EXISTS reward_points_ledger (
    id         BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    account_id BIGINT NOT NULL REFERENCES financial_accounts(id),
    points     BIGINT NOT NULL CHECK (points <> 0),
    reason     VARCHAR(100) NOT NULL,
    journal_id UUID REFERENCES journal_transactions(journal_id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_reward_points_account
    ON reward_points_ledger (account_id);

-- Speeds up "per-customer" derived balances (accrued interest, loans).
CREATE INDEX IF NOT EXISTS idx_ledger_customer_account_meta
    ON ledger_entries ((metadata->>'customer_account_id'))
    WHERE metadata ? 'customer_account_id';

COMMIT;
