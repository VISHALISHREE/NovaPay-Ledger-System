-- 032: cross-border remittance under the Liberalised Remittance Scheme (Part B scenario 2).
--
--   customer_profiles   KYC status and tier (Tier 2 may remit USD 500/month, USD 2,500/year under the scenario's limits) and
--                       residency; international transfers are refused without a verified tier >= 2 profile
--   lrs_transfers       the LRS utilisation counter: one row per posted remittance (financial year, month, USD and INR value,
--                       TCS). It is METADATA, not a ledger entry ("Update Rahul's LRS utilisation counter"); the ledger journal
--                       is the source of truth and reversed journals are excluded when utilisation is summed
--   remittance_receipts the FEMA-compliant remittance receipt (immutable JSON + SHA-256)
--
-- Additive: three new tables and append-only triggers; no existing table, ledger row, hash or chain position is touched.
-- Rollback: DROP TABLE remittance_receipts, lrs_transfers, customer_profiles; (utilisation can be rebuilt from the journals).

SET LOCAL lock_timeout = '5s';

CREATE TABLE customer_profiles (
    owner_reference   VARCHAR(100) PRIMARY KEY,
    kyc_verified      BOOLEAN      NOT NULL DEFAULT FALSE,
    kyc_tier          SMALLINT     NOT NULL DEFAULT 0 CHECK (kyc_tier BETWEEN 0 AND 3),
    residency_country CHAR(2)      NOT NULL DEFAULT 'IN',
    pan               VARCHAR(10),
    updated_by        VARCHAR(100) NOT NULL,
    updated_at        TIMESTAMPTZ  NOT NULL DEFAULT now()
);

CREATE TABLE lrs_transfers (
    lrs_id          UUID          PRIMARY KEY DEFAULT uuid_generate_v7(),
    owner_reference VARCHAR(100)  NOT NULL,
    journal_id      UUID          NOT NULL UNIQUE REFERENCES journal_transactions (journal_id),
    financial_year  VARCHAR(7)    NOT NULL,                    -- e.g. 2026-27 (1 April - 31 March)
    month_key       CHAR(7)       NOT NULL,                    -- YYYY-MM
    currency        CHAR(3)       NOT NULL,
    foreign_amount  NUMERIC(19,4) NOT NULL CHECK (foreign_amount > 0),
    usd_equivalent  NUMERIC(19,4) NOT NULL CHECK (usd_equivalent > 0),
    inr_amount      NUMERIC(19,4) NOT NULL CHECK (inr_amount > 0),
    tcs_amount      NUMERIC(19,4) NOT NULL DEFAULT 0 CHECK (tcs_amount >= 0),
    purpose_code    VARCHAR(20)   NOT NULL,
    created_at      TIMESTAMPTZ   NOT NULL DEFAULT now()
);
CREATE INDEX idx_lrs_owner_fy ON lrs_transfers (owner_reference, financial_year, month_key);

CREATE TABLE remittance_receipts (
    receipt_id      UUID         PRIMARY KEY DEFAULT uuid_generate_v7(),
    receipt_number  VARCHAR(40)  NOT NULL UNIQUE,
    journal_id      UUID         NOT NULL UNIQUE REFERENCES journal_transactions (journal_id),
    owner_reference VARCHAR(100) NOT NULL,
    document        JSONB        NOT NULL,
    document_sha256 CHAR(64)     NOT NULL,
    created_at      TIMESTAMPTZ  NOT NULL DEFAULT now()
);

CREATE TRIGGER trg_lrs_transfers_immutable BEFORE UPDATE OR DELETE ON lrs_transfers
    FOR EACH ROW EXECUTE FUNCTION prevent_row_mutation();
CREATE TRIGGER trg_remittance_receipts_immutable BEFORE UPDATE OR DELETE ON remittance_receipts
    FOR EACH ROW EXECUTE FUNCTION prevent_row_mutation();
