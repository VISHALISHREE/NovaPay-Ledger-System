-- 013: monthly-partitioned WARM ARCHIVE of the ledger + archive manifests.
--
-- Why not partition ledger_entries itself (ADR-003): PostgreSQL requires every
-- unique constraint of a partitioned table to contain the partition key, so
-- UNIQUE(chain_position) and UNIQUE(idempotency_key) - the foundations of the
-- hash chain and of idempotency - would degrade to per-month uniqueness, and the
-- live table would need a copy-and-swap under an exclusive lock. The hot table
-- stays the single authority; this table holds VERIFIED COPIES of closed
-- months, with hashes preserved byte-for-byte.
--
--   ledger_entries_archive    PARTITION BY RANGE (effective_date), UTC months
--   archive_manifests         one row per archived month: counts, chain range,
--                             first/last hash, content digest
--   archive_cold_exports      one row per cold (file) export of a manifest
--   ensure_ledger_archive_partition(date)   idempotent partition creation
--
-- All three tables are append-only (prevent_row_mutation, migration 011).
-- Additive; nothing in the ledger is touched.
--
-- Rollback (safe while the hot ledger_entries table still holds every row, which
-- this system guarantees: it never deletes hot rows):
--   DROP TABLE archive_cold_exports;
--   DROP TABLE archive_manifests;
--   DROP TABLE ledger_entries_archive;   -- drops its partitions
--   DROP FUNCTION ensure_ledger_archive_partition(date);
-- Forward-only once an operator has released hot rows after a verified cold
-- export (a manual, audited procedure not performed by any script here).

BEGIN;

CREATE TABLE IF NOT EXISTS ledger_entries_archive (
    entry_id        UUID          NOT NULL,
    journal_id      UUID          NOT NULL REFERENCES journal_transactions(journal_id),
    account_id      BIGINT        NOT NULL REFERENCES financial_accounts(id),
    entry_type      VARCHAR(10)   NOT NULL CHECK (entry_type IN ('DEBIT','CREDIT')),
    amount          NUMERIC(19,4) NOT NULL CHECK (amount > 0),
    currency        CHAR(3)       NOT NULL,
    effective_date  TIMESTAMPTZ   NOT NULL,
    posted_at       TIMESTAMPTZ   NOT NULL,
    created_by      VARCHAR(100)  NOT NULL,
    reference_type  VARCHAR(50),
    reference_id    UUID,
    narrative       TEXT,
    hash            CHAR(64),
    previous_hash   CHAR(64),
    metadata        JSONB         NOT NULL,
    created_at      TIMESTAMPTZ   NOT NULL,
    idempotency_key VARCHAR(255)  NOT NULL,
    chain_position  BIGINT        NOT NULL,
    archived_at     TIMESTAMPTZ   NOT NULL DEFAULT now(),
    PRIMARY KEY (entry_id, effective_date),
    UNIQUE (chain_position, effective_date)
) PARTITION BY RANGE (effective_date);

-- Warm tier: reduced indexing (lookup by chain position / account only).
CREATE INDEX IF NOT EXISTS idx_archive_chain_position
    ON ledger_entries_archive (chain_position);
CREATE INDEX IF NOT EXISTS idx_archive_account
    ON ledger_entries_archive (account_id, effective_date);

CREATE TABLE IF NOT EXISTS archive_manifests (
    manifest_id        UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    period_start       TIMESTAMPTZ NOT NULL,
    period_end         TIMESTAMPTZ NOT NULL,
    row_count          BIGINT      NOT NULL CHECK (row_count >= 0),
    min_chain_position BIGINT,
    max_chain_position BIGINT,
    first_entry_hash   CHAR(64),
    last_entry_hash    CHAR(64),
    content_digest     CHAR(64)    NOT NULL,
    archived_by        VARCHAR(100) NOT NULL,
    archived_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT uq_archive_manifest_period UNIQUE (period_start)
);

CREATE TABLE IF NOT EXISTS archive_cold_exports (
    export_id    UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    manifest_id  UUID NOT NULL REFERENCES archive_manifests(manifest_id),
    file_name    TEXT NOT NULL,
    file_sha256  CHAR(64) NOT NULL,
    row_count    BIGINT NOT NULL,
    exported_by  VARCHAR(100) NOT NULL,
    exported_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT uq_cold_export_manifest UNIQUE (manifest_id)
);

DROP TRIGGER IF EXISTS prevent_archive_update ON ledger_entries_archive;
CREATE TRIGGER prevent_archive_update BEFORE UPDATE ON ledger_entries_archive
    FOR EACH ROW EXECUTE FUNCTION prevent_row_mutation();
DROP TRIGGER IF EXISTS prevent_archive_delete ON ledger_entries_archive;
CREATE TRIGGER prevent_archive_delete BEFORE DELETE ON ledger_entries_archive
    FOR EACH ROW EXECUTE FUNCTION prevent_row_mutation();

DROP TRIGGER IF EXISTS prevent_manifest_update ON archive_manifests;
CREATE TRIGGER prevent_manifest_update BEFORE UPDATE ON archive_manifests
    FOR EACH ROW EXECUTE FUNCTION prevent_row_mutation();
DROP TRIGGER IF EXISTS prevent_manifest_delete ON archive_manifests;
CREATE TRIGGER prevent_manifest_delete BEFORE DELETE ON archive_manifests
    FOR EACH ROW EXECUTE FUNCTION prevent_row_mutation();

DROP TRIGGER IF EXISTS prevent_cold_export_update ON archive_cold_exports;
CREATE TRIGGER prevent_cold_export_update BEFORE UPDATE ON archive_cold_exports
    FOR EACH ROW EXECUTE FUNCTION prevent_row_mutation();
DROP TRIGGER IF EXISTS prevent_cold_export_delete ON archive_cold_exports;
CREATE TRIGGER prevent_cold_export_delete BEFORE DELETE ON archive_cold_exports
    FOR EACH ROW EXECUTE FUNCTION prevent_row_mutation();

-- Idempotent partition creation. Month boundaries are UTC and written with an
-- explicit +00 offset so they never depend on the session TimeZone.
CREATE OR REPLACE FUNCTION ensure_ledger_archive_partition(p_month DATE)
RETURNS TEXT AS $$
DECLARE
    start_d DATE := date_trunc('month', p_month)::date;
    end_d   DATE := (date_trunc('month', p_month) + INTERVAL '1 month')::date;
    part    TEXT := 'ledger_entries_archive_' || to_char(start_d, 'YYYY_MM');
BEGIN
    IF to_regclass(part) IS NULL THEN
        EXECUTE format(
            'CREATE TABLE %I PARTITION OF ledger_entries_archive '
            'FOR VALUES FROM (%L) TO (%L)',
            part,
            to_char(start_d, 'YYYY-MM-DD') || ' 00:00:00+00',
            to_char(end_d,   'YYYY-MM-DD') || ' 00:00:00+00');
    END IF;
    RETURN part;
END;
$$ LANGUAGE plpgsql;

COMMIT;
