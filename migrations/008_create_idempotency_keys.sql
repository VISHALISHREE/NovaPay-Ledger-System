-- 008: API-level idempotency keys (spec A9.1), scoped per user.
--
-- Additive: new table only, no ledger data touched. The global UNIQUE
-- constraint on journal_transactions.idempotency_key remains the ledger-level
-- backstop. The API derives the ledger key as "<user>:<client key>:g<generation>"
-- so identical client keys from different users never collide.
--
-- Deviation from A9.1 (documented in docs/architecture/ADR-005-idempotency.md):
-- a partial unique index "WHERE expires_at > NOW()" is impossible in
-- PostgreSQL (NOW() is not immutable). Expiry is handled by rotating
-- `generation` when an expired key is reused.
--
-- Rollback (bookkeeping only; safe because the ledger keeps its own key):
--   DROP TABLE idempotency_keys;

BEGIN;

CREATE TABLE IF NOT EXISTS idempotency_keys (
    id              BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id         VARCHAR(100) NOT NULL,
    idempotency_key VARCHAR(128) NOT NULL,
    generation      INTEGER      NOT NULL DEFAULT 1,
    endpoint        VARCHAR(100) NOT NULL,
    request_hash    CHAR(64)     NOT NULL,
    status          VARCHAR(12)  NOT NULL
        CHECK (status IN ('PROCESSING', 'COMPLETED', 'FAILED')),
    response_status INTEGER,
    response_body   JSONB,
    journal_id      UUID REFERENCES journal_transactions(journal_id),
    created_at      TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    updated_at      TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    expires_at      TIMESTAMPTZ  NOT NULL,
    CONSTRAINT uq_idempotency_user_key UNIQUE (user_id, idempotency_key)
);

CREATE INDEX IF NOT EXISTS idx_idempotency_expires_at
    ON idempotency_keys (expires_at);

COMMIT;
