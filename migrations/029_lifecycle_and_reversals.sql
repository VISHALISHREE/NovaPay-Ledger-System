-- 029: persisted transaction lifecycle (spec A4.1) and the reversals table (spec A5.3).
--
-- transaction_lifecycle_events: an append-only log of the state machine INITIATED -> PROCESSING -> POSTED | FAILED,
--   INITIATED -> REJECTED, and POSTED -> REVERSAL_PENDING -> REVERSED. A CHECK constraint allows ONLY the transitions of
--   the A4.1 table; UPDATE/DELETE are rejected by the existing prevent_row_mutation() trigger. This replaces the earlier
--   "INITIATED / REVERSAL_PENDING are not persisted" deviation (ADR-008 Decision 1) with a real persisted history.
--
-- reversals: one row per posted reversal, UNIQUE (original_transaction_id, reversal_idempotency_key) exactly as A5.3 asks
--   (plus UNIQUE (original_transaction_id): a transaction can be reversed once). It carries the reason, so the Reversal
--   Summary report (A6.3) is a plain query. Existing reversal journals are backfilled below.
--
-- Additive: two new tables and one backfill INSERT ... SELECT into the new table. No existing table, ledger row, hash or
-- chain position is modified.
--
-- Rollback: DROP TABLE reversals; DROP TABLE transaction_lifecycle_events;  (derived/bookkeeping data; the reversal
-- journals themselves live in journal_transactions/ledger_entries and are untouched).

SET LOCAL lock_timeout = '5s';

CREATE TABLE transaction_lifecycle_events (
    event_id         UUID         PRIMARY KEY DEFAULT uuid_generate_v7(),
    journal_id       UUID,
    user_id          VARCHAR(100) NOT NULL,
    idempotency_key  VARCHAR(255) NOT NULL,
    transaction_type VARCHAR(50)  NOT NULL,
    from_state       VARCHAR(16),
    to_state         VARCHAR(16)  NOT NULL,
    detail           TEXT,
    occurred_at      TIMESTAMPTZ  NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT lifecycle_state_valid CHECK (
        to_state IN ('INITIATED','PROCESSING','POSTED','FAILED','REJECTED','REVERSAL_PENDING','REVERSED')
        AND (from_state IS NULL OR from_state IN ('INITIATED','PROCESSING','POSTED','FAILED','REJECTED','REVERSAL_PENDING','REVERSED'))),
    -- NULL-safe on purpose: a CHECK passes when its condition is NULL, so every branch is wrapped in COALESCE
    CONSTRAINT lifecycle_transition_allowed CHECK (
           (from_state IS NULL AND to_state = 'INITIATED')
        OR (COALESCE(from_state, '') = 'INITIATED' AND to_state IN ('PROCESSING', 'REJECTED'))
        OR (COALESCE(from_state, '') = 'PROCESSING' AND to_state IN ('POSTED', 'FAILED'))
        OR (COALESCE(from_state, '') = 'POSTED' AND to_state = 'REVERSAL_PENDING')
        OR (COALESCE(from_state, '') = 'REVERSAL_PENDING' AND to_state = 'REVERSED'))
);
CREATE INDEX idx_lifecycle_journal ON transaction_lifecycle_events (journal_id, occurred_at);
CREATE INDEX idx_lifecycle_key ON transaction_lifecycle_events (user_id, idempotency_key, occurred_at);
CREATE TRIGGER trg_lifecycle_events_immutable BEFORE UPDATE OR DELETE ON transaction_lifecycle_events
    FOR EACH ROW EXECUTE FUNCTION prevent_row_mutation();

CREATE TABLE reversals (
    reversal_id               UUID         PRIMARY KEY DEFAULT uuid_generate_v7(),
    original_transaction_id   UUID         NOT NULL REFERENCES journal_transactions (journal_id),
    reversal_journal_id       UUID         NOT NULL UNIQUE REFERENCES journal_transactions (journal_id),
    reversal_idempotency_key  VARCHAR(255) NOT NULL,
    reason                    TEXT         NOT NULL,
    reversed_by               VARCHAR(100) NOT NULL,
    created_at                TIMESTAMPTZ  NOT NULL DEFAULT now(),
    CONSTRAINT uq_reversals_original_key UNIQUE (original_transaction_id, reversal_idempotency_key),
    CONSTRAINT uq_reversals_original UNIQUE (original_transaction_id)
);
CREATE INDEX idx_reversals_created_at ON reversals (created_at);
CREATE TRIGGER trg_reversals_immutable BEFORE UPDATE OR DELETE ON reversals
    FOR EACH ROW EXECUTE FUNCTION prevent_row_mutation();

-- Backfill from the reversal journals that already exist (reason is the text after "Reversal of <TYPE>: ").
INSERT INTO reversals (original_transaction_id, reversal_journal_id, reversal_idempotency_key, reason, reversed_by, created_at)
SELECT r.reference_id, r.journal_id, r.idempotency_key,
       COALESCE(NULLIF(regexp_replace(COALESCE(r.description, ''), '^Reversal of [A-Z0-9_]+: ?', ''), ''), 'Transaction reversal'),
       r.created_by, COALESCE(r.posted_at, r.created_at)
FROM journal_transactions r
WHERE r.transaction_type = 'REVERSAL' AND r.status = 'POSTED' AND r.reference_id IS NOT NULL
ON CONFLICT DO NOTHING;
