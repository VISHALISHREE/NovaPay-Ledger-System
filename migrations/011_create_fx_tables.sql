-- 011: exchange rate snapshots and FX conversion audit records (spec A3.1).
--
-- Additive. Both tables are append-only: UPDATE and DELETE are blocked by
-- triggers (spec: "rates are never updated, only new snapshots inserted").
-- A pair's CURRENT rate is the snapshot with the latest valid_from <= now;
-- a newer snapshot supersedes an older one without modifying it.
--
-- Per-currency system accounts (USD/EUR) are created by seeds/fx_system_accounts.sql,
-- not here, so account IDs on a clean database stay identical to history.
--
-- Rollback (empty tables only):
--   DROP TABLE fx_conversions; DROP TABLE exchange_rate_snapshots;
--   DROP FUNCTION prevent_row_mutation();

BEGIN;

CREATE OR REPLACE FUNCTION prevent_row_mutation()
RETURNS TRIGGER AS $$
BEGIN
    RAISE EXCEPTION '% is append-only: UPDATE and DELETE are prohibited.',
        TG_TABLE_NAME;
END;
$$ LANGUAGE plpgsql;

CREATE TABLE IF NOT EXISTS exchange_rate_snapshots (
    snapshot_id    UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    base_currency  CHAR(3)       NOT NULL,
    quote_currency CHAR(3)       NOT NULL,
    rate           NUMERIC(18,8) NOT NULL CHECK (rate > 0),
    inverse_rate   NUMERIC(18,8) NOT NULL CHECK (inverse_rate > 0),
    source         VARCHAR(50)   NOT NULL,
    captured_at    TIMESTAMPTZ   NOT NULL,
    valid_from     TIMESTAMPTZ   NOT NULL,
    valid_until    TIMESTAMPTZ,
    created_by     VARCHAR(100)  NOT NULL DEFAULT 'SYSTEM',
    created_at     TIMESTAMPTZ   NOT NULL DEFAULT NOW(),
    CHECK (base_currency <> quote_currency),
    CHECK (valid_until IS NULL OR valid_until > valid_from),
    CONSTRAINT uq_rate_snapshot UNIQUE (base_currency, quote_currency, source, valid_from)
);

CREATE INDEX IF NOT EXISTS idx_rate_pair_validity
    ON exchange_rate_snapshots (base_currency, quote_currency, valid_from DESC);

CREATE TRIGGER prevent_rate_update BEFORE UPDATE ON exchange_rate_snapshots
    FOR EACH ROW EXECUTE FUNCTION prevent_row_mutation();
CREATE TRIGGER prevent_rate_delete BEFORE DELETE ON exchange_rate_snapshots
    FOR EACH ROW EXECUTE FUNCTION prevent_row_mutation();

CREATE TABLE IF NOT EXISTS fx_conversions (
    journal_id          UUID PRIMARY KEY REFERENCES journal_transactions(journal_id),
    snapshot_id         UUID NOT NULL REFERENCES exchange_rate_snapshots(snapshot_id),
    source_account_id   BIGINT NOT NULL REFERENCES financial_accounts(id),
    target_account_id   BIGINT NOT NULL REFERENCES financial_accounts(id),
    source_currency     CHAR(3) NOT NULL,
    target_currency     CHAR(3) NOT NULL,
    source_amount       NUMERIC(19,4) NOT NULL CHECK (source_amount > 0),
    gross_target_amount NUMERIC(19,4) NOT NULL,
    markup_amount       NUMERIC(19,4) NOT NULL CHECK (markup_amount >= 0),
    net_target_amount   NUMERIC(19,4) NOT NULL CHECK (net_target_amount > 0),
    applied_rate        NUMERIC(18,8) NOT NULL,
    markup_rate         NUMERIC(9,6)  NOT NULL,
    purpose_code        VARCHAR(20)   NOT NULL,
    created_by          VARCHAR(100)  NOT NULL,
    created_at          TIMESTAMPTZ   NOT NULL DEFAULT NOW()
);

CREATE TRIGGER prevent_fx_conversion_update BEFORE UPDATE ON fx_conversions
    FOR EACH ROW EXECUTE FUNCTION prevent_row_mutation();
CREATE TRIGGER prevent_fx_conversion_delete BEFORE DELETE ON fx_conversions
    FOR EACH ROW EXECUTE FUNCTION prevent_row_mutation();

COMMIT;
