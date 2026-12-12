-- 035: third-party balance confirmations (Part C case study 3, question 2: external reconciliation interface that independently
-- verifies large-balance entries against custodian confirmations and prevents forged confirmations entering the system).
--
-- Two append-only tables (UPDATE/DELETE blocked by the existing prevent_row_mutation() trigger from migration 011):
--   balance_confirmations  one row per submitted confirmation INCLUDING rejected (forged / unknown-key / replayed) attempts, so an
--                          attack is itself an audit record. Holds the signed claim, the ledger balance observed at receipt, the
--                          difference and the outcome (MATCHED | DISCREPANCY | REJECTED_SIGNATURE).
--   confirmation_reviews   maker-checker decisions. A large confirmed balance becomes ACCEPTED only after two distinct approvers,
--                          neither of whom is the submitter. Status is derived from these rows, never updated in place.
-- No ledger row, hash, chain position or existing table is touched; confirmations never post to the ledger.
--
-- Rollback (empty tables only): DROP TABLE confirmation_reviews; DROP TABLE balance_confirmations;

BEGIN;
SET LOCAL lock_timeout = '5s';

CREATE TABLE balance_confirmations (
    confirmation_id     UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    custodian           VARCHAR(100)  NOT NULL,
    key_id              VARCHAR(100)  NOT NULL,
    account_id          BIGINT        NOT NULL REFERENCES financial_accounts(id),
    currency            CHAR(3)       NOT NULL,
    confirmed_balance   NUMERIC(19,4) NOT NULL,
    as_of_date          DATE          NOT NULL,
    document_sha256     CHAR(64)      NOT NULL,
    signature           VARCHAR(200)  NOT NULL,
    outcome             VARCHAR(20)   NOT NULL CHECK (outcome IN ('MATCHED', 'DISCREPANCY', 'REJECTED_SIGNATURE')),
    reject_reason       VARCHAR(200),
    ledger_balance      NUMERIC(19,4),
    difference          NUMERIC(19,4),
    ledger_chain_position BIGINT,
    requires_two_approvals BOOLEAN    NOT NULL DEFAULT FALSE,
    submitted_by        VARCHAR(100)  NOT NULL,
    received_at         TIMESTAMPTZ   NOT NULL DEFAULT now(),
    CHECK ((outcome = 'REJECTED_SIGNATURE') = (reject_reason IS NOT NULL))
);
-- replay protection: a verified document is accepted once
CREATE UNIQUE INDEX uq_balance_confirmations_document ON balance_confirmations (document_sha256)
    WHERE outcome <> 'REJECTED_SIGNATURE';
CREATE INDEX idx_balance_confirmations_account ON balance_confirmations (account_id, as_of_date DESC);

CREATE TABLE confirmation_reviews (
    review_id       UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    confirmation_id UUID         NOT NULL REFERENCES balance_confirmations(confirmation_id),
    reviewer        VARCHAR(100) NOT NULL,
    decision        VARCHAR(10)  NOT NULL CHECK (decision IN ('APPROVE', 'REJECT')),
    note            VARCHAR(500),
    reviewed_at     TIMESTAMPTZ  NOT NULL DEFAULT now(),
    UNIQUE (confirmation_id, reviewer)
);

CREATE TRIGGER trg_balance_confirmations_append_only BEFORE UPDATE OR DELETE ON balance_confirmations
    FOR EACH ROW EXECUTE FUNCTION prevent_row_mutation();
CREATE TRIGGER trg_confirmation_reviews_append_only BEFORE UPDATE OR DELETE ON confirmation_reviews
    FOR EACH ROW EXECUTE FUNCTION prevent_row_mutation();

COMMIT;
