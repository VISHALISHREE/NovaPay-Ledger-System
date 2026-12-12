-- 031: account closure orchestration (Part B scenario 4) and pending merchant refunds.
--
--   financial_accounts.closed_at         timestamp of closure ("Mark the account as CLOSED with a timestamp")
--   financial_accounts status 'CLOSING'  new state: only the transactions needed for closure are permitted
--   pending_refunds                      a merchant refund that was initiated but has not settled yet (not a ledger entry
--                                        until it settles; settlement posts a normal refund journal)
--   account_closures                     one row per closure process: steps taken, payout, final statement summary
--   trigger ledger_entries_closed_account_guard
--                                        "No further entries allowed": the database itself refuses a new ledger entry on a
--                                        CLOSED account (the closure sweep marks the account CLOSED AFTER its own entries are
--                                        written, in the same transaction)
--
-- Additive and online: a nullable ADD COLUMN (no rewrite), two new tables, a CHECK constraint re-created with one more allowed
-- value (the accounts table is small; the constraint is added NOT VALID and validated), and one new BEFORE INSERT trigger.
-- No ledger row, hash or chain position is modified.
--
-- Rollback: DROP TRIGGER ledger_entries_closed_account_guard ON ledger_entries; DROP FUNCTION ledger_entries_closed_account_guard();
-- DROP TABLE account_closures, pending_refunds; restore the original CHECK (status IN ('ACTIVE','FROZEN','CLOSED')) once no account is
-- CLOSING; ALTER TABLE financial_accounts DROP COLUMN closed_at (loses only closure timestamps).

SET LOCAL lock_timeout = '5s';

ALTER TABLE financial_accounts ADD COLUMN closed_at TIMESTAMPTZ;
ALTER TABLE financial_accounts DROP CONSTRAINT financial_accounts_status_check;
ALTER TABLE financial_accounts ADD CONSTRAINT financial_accounts_status_check
    CHECK (status IN ('ACTIVE', 'FROZEN', 'CLOSING', 'CLOSED')) NOT VALID;
ALTER TABLE financial_accounts VALIDATE CONSTRAINT financial_accounts_status_check;
-- accounts closed before this migration have no timestamp; they keep NULL (history is not rewritten)

CREATE TABLE pending_refunds (
    refund_id             UUID          PRIMARY KEY DEFAULT uuid_generate_v7(),
    account_id            BIGINT        NOT NULL REFERENCES financial_accounts (id),
    original_journal_id   UUID          NOT NULL REFERENCES journal_transactions (journal_id),
    amount                NUMERIC(19,4) NOT NULL CHECK (amount > 0),
    currency              CHAR(3)       NOT NULL,
    merchant_id           VARCHAR(40),
    reason                VARCHAR(200)  NOT NULL,
    status                VARCHAR(10)   NOT NULL DEFAULT 'PENDING' CHECK (status IN ('PENDING', 'SETTLED', 'CANCELLED')),
    initiated_by          VARCHAR(100)  NOT NULL,
    initiated_at          TIMESTAMPTZ   NOT NULL DEFAULT now(),
    resolved_by           VARCHAR(100),
    resolved_at           TIMESTAMPTZ,
    settlement_journal_id UUID          REFERENCES journal_transactions (journal_id),
    resolution_note       TEXT
);
CREATE INDEX idx_pending_refunds_account_pending ON pending_refunds (account_id) WHERE status = 'PENDING';

CREATE TABLE account_closures (
    closure_id         UUID          PRIMARY KEY DEFAULT uuid_generate_v7(),
    owner_reference    VARCHAR(100)  NOT NULL,
    status             VARCHAR(20)   NOT NULL DEFAULT 'IN_PROGRESS'
                       CHECK (status IN ('IN_PROGRESS', 'WAITING_REFUND', 'COMPLETED', 'CANCELLED')),
    requested_by       VARCHAR(100)  NOT NULL,
    bank_reference     VARCHAR(64)   NOT NULL,
    steps              JSONB         NOT NULL DEFAULT '[]'::jsonb,
    payout_total       NUMERIC(19,4),
    payout_currency    CHAR(3),
    sweep_journal_id   UUID          REFERENCES journal_transactions (journal_id),
    final_statement    JSONB,
    started_at         TIMESTAMPTZ   NOT NULL DEFAULT now(),
    completed_at       TIMESTAMPTZ
);
CREATE UNIQUE INDEX uq_account_closure_one_open_per_owner ON account_closures (owner_reference)
    WHERE status IN ('IN_PROGRESS', 'WAITING_REFUND');

CREATE OR REPLACE FUNCTION ledger_entries_closed_account_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF EXISTS (SELECT 1 FROM financial_accounts WHERE id = NEW.account_id AND status = 'CLOSED') THEN
        RAISE EXCEPTION 'Account % is CLOSED: no further ledger entries are allowed.', NEW.account_id
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER ledger_entries_closed_account_guard BEFORE INSERT ON ledger_entries
    FOR EACH ROW EXECUTE FUNCTION ledger_entries_closed_account_guard();
