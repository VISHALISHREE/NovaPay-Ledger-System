-- 033: end-of-day merchant settlement run (Part B scenario 1).
--
--   settlement_runs   one row per daily run: before/after trial-balance verdicts (both must balance) and a summary
--   settlement_lines  one row per merchant + currency: gross, returns netted (chargebacks/refunds), platform fee, GST, net,
--                     settlement reference, status SETTLED | CARRIED_FORWARD
--   settlement_items  every payment / return journal that a SETTLED line covered; UNIQUE (journal_id) makes a journal impossible
--                     to settle twice, and anything NOT listed is automatically picked up by the next run (carry-forward)
--
-- Purely additive: three new tables. The settlement journals themselves are ordinary immutable ledger journals.
-- Rollback: DROP TABLE settlement_items, settlement_lines, settlement_runs; (reports only; ledger rows are untouched and the
-- items can be rebuilt from the settlement journals' metadata).

SET LOCAL lock_timeout = '5s';

CREATE TABLE settlement_runs (
    run_id         UUID         PRIMARY KEY DEFAULT uuid_generate_v7(),
    run_date       DATE         NOT NULL,
    status         VARCHAR(12)  NOT NULL DEFAULT 'RUNNING' CHECK (status IN ('RUNNING', 'COMPLETED', 'FAILED')),
    started_by     VARCHAR(100) NOT NULL,
    started_at     TIMESTAMPTZ  NOT NULL DEFAULT now(),
    completed_at   TIMESTAMPTZ,
    trial_balance_before JSONB,
    trial_balance_after  JSONB,
    summary        JSONB
);
CREATE UNIQUE INDEX uq_settlement_run_per_date ON settlement_runs (run_date) WHERE status IN ('RUNNING', 'COMPLETED');

CREATE TABLE settlement_lines (
    line_id               UUID          PRIMARY KEY DEFAULT uuid_generate_v7(),
    run_id                UUID          NOT NULL REFERENCES settlement_runs (run_id),
    merchant_id           VARCHAR(40)   NOT NULL,
    merchant_name         VARCHAR(100),
    currency              CHAR(3)       NOT NULL,
    gross_amount          NUMERIC(19,4) NOT NULL,
    returns_netted        NUMERIC(19,4) NOT NULL DEFAULT 0,
    fee_amount            NUMERIC(19,4) NOT NULL DEFAULT 0,
    gst_amount            NUMERIC(19,4) NOT NULL DEFAULT 0,
    net_amount            NUMERIC(19,4) NOT NULL,
    status                VARCHAR(16)   NOT NULL CHECK (status IN ('SETTLED', 'CARRIED_FORWARD')),
    settlement_reference  VARCHAR(40),
    journal_id            UUID          REFERENCES journal_transactions (journal_id),
    detail                TEXT,
    created_at            TIMESTAMPTZ   NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX uq_settlement_reference ON settlement_lines (settlement_reference) WHERE settlement_reference IS NOT NULL;
CREATE UNIQUE INDEX uq_settlement_line_merchant_run ON settlement_lines (run_id, merchant_id, currency);

CREATE TABLE settlement_items (
    journal_id   UUID          PRIMARY KEY REFERENCES journal_transactions (journal_id),
    kind         VARCHAR(8)    NOT NULL CHECK (kind IN ('PAYMENT', 'RETURN')),
    run_id       UUID          NOT NULL REFERENCES settlement_runs (run_id),
    merchant_id  VARCHAR(40)   NOT NULL,
    currency     CHAR(3)       NOT NULL,
    amount       NUMERIC(19,4) NOT NULL
);
CREATE INDEX idx_settlement_items_run ON settlement_items (run_id, merchant_id);
