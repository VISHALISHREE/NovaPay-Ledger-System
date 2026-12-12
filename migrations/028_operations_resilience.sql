-- 028: operational resilience tables (spec A10.5 graceful degradation; A9.3 cleanup support).
--
--   system_settings      - runtime mode (NORMAL | READ_ONLY) shared by every API worker (read-only degradation mode)
--   ops_alerts           - operations alerts (hash-chain quarantine, dead-lettered payments, degraded dependencies)
--   quarantined_entries  - ledger entries whose hash verification failed; the ledger row itself is NEVER modified
--   payment_retry_queue  - transactions queued for retry while the payment gateway is unavailable
--   dead_letter_queue    - queued transactions that failed after the maximum number of retries
--
-- Purely additive: five new tables, no change to any existing table, no ledger row, hash or chain position touched.
-- quarantined_entries deliberately has no foreign key to ledger_entries (a quarantine record must survive any later
-- storage change such as partitioning, and must never lock or block the ledger).
--
-- Rollback: DROP TABLE dead_letter_queue, payment_retry_queue, quarantined_entries, ops_alerts, system_settings;
-- (operational bookkeeping only; no financial data is stored here).

SET LOCAL lock_timeout = '5s';

CREATE TABLE system_settings (
    key         VARCHAR(64)  PRIMARY KEY,
    value       VARCHAR(200) NOT NULL,
    reason      TEXT,
    updated_by  VARCHAR(100) NOT NULL,
    updated_at  TIMESTAMPTZ  NOT NULL DEFAULT now()
);
INSERT INTO system_settings (key, value, reason, updated_by) VALUES ('mode', 'NORMAL', 'initial state', 'SYSTEM');

CREATE TABLE ops_alerts (
    alert_id         UUID         PRIMARY KEY DEFAULT uuid_generate_v7(),
    severity         VARCHAR(10)  NOT NULL CHECK (severity IN ('INFO', 'WARNING', 'CRITICAL')),
    category         VARCHAR(40)  NOT NULL,
    message          TEXT         NOT NULL,
    details          JSONB        NOT NULL DEFAULT '{}'::jsonb,
    dedupe_key       VARCHAR(200),
    status           VARCHAR(14)  NOT NULL DEFAULT 'OPEN' CHECK (status IN ('OPEN', 'ACKNOWLEDGED', 'RESOLVED')),
    created_at       TIMESTAMPTZ  NOT NULL DEFAULT now(),
    acknowledged_by  VARCHAR(100),
    acknowledged_at  TIMESTAMPTZ
);
-- one OPEN alert per dedupe key: a repeating condition raises one alert, not thousands
CREATE UNIQUE INDEX uq_ops_alert_open_dedupe ON ops_alerts (dedupe_key) WHERE status = 'OPEN' AND dedupe_key IS NOT NULL;
CREATE INDEX idx_ops_alerts_status_created ON ops_alerts (status, created_at DESC);

CREATE TABLE quarantined_entries (
    quarantine_id  UUID         PRIMARY KEY DEFAULT uuid_generate_v7(),
    entry_id       UUID         NOT NULL,
    chain_position BIGINT       NOT NULL,
    journal_id     UUID,
    reason         VARCHAR(40)  NOT NULL,
    detail         TEXT,
    status         VARCHAR(12)  NOT NULL DEFAULT 'QUARANTINED' CHECK (status IN ('QUARANTINED', 'RELEASED')),
    detected_by    VARCHAR(100) NOT NULL,
    detected_at    TIMESTAMPTZ  NOT NULL DEFAULT now(),
    released_by    VARCHAR(100),
    released_at    TIMESTAMPTZ,
    release_note   TEXT
);
CREATE UNIQUE INDEX uq_quarantine_active_position ON quarantined_entries (chain_position) WHERE status = 'QUARANTINED';

CREATE TABLE payment_retry_queue (
    queue_id         UUID         PRIMARY KEY DEFAULT uuid_generate_v7(),
    user_id          VARCHAR(100) NOT NULL,
    idempotency_key  VARCHAR(128) NOT NULL,
    request_hash     CHAR(64)     NOT NULL,
    transaction_type VARCHAR(50)  NOT NULL,
    request_body     JSONB        NOT NULL,
    dependency       VARCHAR(40)  NOT NULL,
    status           VARCHAR(12)  NOT NULL DEFAULT 'QUEUED'
                     CHECK (status IN ('QUEUED', 'PROCESSING', 'COMPLETED', 'DEAD')),
    attempts         INTEGER      NOT NULL DEFAULT 0,
    max_attempts     INTEGER      NOT NULL,
    next_attempt_at  TIMESTAMPTZ  NOT NULL,
    last_error       TEXT,
    journal_id       UUID,
    created_at       TIMESTAMPTZ  NOT NULL DEFAULT now(),
    updated_at       TIMESTAMPTZ  NOT NULL DEFAULT now(),
    completed_at     TIMESTAMPTZ
);
-- a (user, key) can be queued at most once at a time; a finished entry does not block a new generation of the key
CREATE UNIQUE INDEX uq_retry_queue_active_key ON payment_retry_queue (user_id, idempotency_key)
    WHERE status IN ('QUEUED', 'PROCESSING');
CREATE INDEX idx_retry_queue_due ON payment_retry_queue (next_attempt_at) WHERE status = 'QUEUED';

CREATE TABLE dead_letter_queue (
    dlq_id           UUID         PRIMARY KEY DEFAULT uuid_generate_v7(),
    queue_id         UUID         NOT NULL REFERENCES payment_retry_queue (queue_id),
    user_id          VARCHAR(100) NOT NULL,
    idempotency_key  VARCHAR(128) NOT NULL,
    transaction_type VARCHAR(50)  NOT NULL,
    request_body     JSONB        NOT NULL,
    dependency       VARCHAR(40)  NOT NULL,
    attempts         INTEGER      NOT NULL,
    last_error       TEXT,
    status           VARCHAR(12)  NOT NULL DEFAULT 'DEAD' CHECK (status IN ('DEAD', 'REQUEUED', 'DISCARDED')),
    dead_at          TIMESTAMPTZ  NOT NULL DEFAULT now(),
    resolved_by      VARCHAR(100),
    resolved_at      TIMESTAMPTZ,
    resolution_note  TEXT
);
CREATE INDEX idx_dlq_status ON dead_letter_queue (status, dead_at DESC);
