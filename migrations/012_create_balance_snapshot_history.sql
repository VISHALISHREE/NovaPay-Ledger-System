-- 012: immutable point-in-time balance snapshots (Stage 7).
--
-- balance_snapshots (009) is a live per-account cache. These tables are
-- *historical* snapshots cut at a ledger chain position. They are derived
-- data: the ledger stays authoritative and every snapshot can be re-verified
-- against it (GET /reports/snapshots/{id}/verify).
--
--   UNIQUE (chain_position) on the set = duplicate-snapshot protection: a
--   second snapshot of an unchanged ledger returns the existing one.
--   Both tables are append-only (prevent_row_mutation from migration 011).
--
-- Additive, no data touched. Rollback (derived data only):
--   DROP TABLE balance_snapshot_lines; DROP TABLE balance_snapshot_sets;

BEGIN;

CREATE TABLE IF NOT EXISTS balance_snapshot_sets (
    snapshot_id    UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    chain_position BIGINT      NOT NULL,
    chain_hash     CHAR(64),
    account_count  INTEGER     NOT NULL,
    created_by     VARCHAR(100) NOT NULL,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT uq_snapshot_set_position UNIQUE (chain_position)
);

CREATE TABLE IF NOT EXISTS balance_snapshot_lines (
    snapshot_id    UUID    NOT NULL REFERENCES balance_snapshot_sets(snapshot_id),
    account_id     BIGINT  NOT NULL REFERENCES financial_accounts(id),
    currency       CHAR(3) NOT NULL,
    total_debits   NUMERIC(19,4) NOT NULL,
    total_credits  NUMERIC(19,4) NOT NULL,
    entry_count    BIGINT  NOT NULL,
    PRIMARY KEY (snapshot_id, account_id)
);

DROP TRIGGER IF EXISTS prevent_snapshot_set_update ON balance_snapshot_sets;
CREATE TRIGGER prevent_snapshot_set_update BEFORE UPDATE ON balance_snapshot_sets
    FOR EACH ROW EXECUTE FUNCTION prevent_row_mutation();
DROP TRIGGER IF EXISTS prevent_snapshot_set_delete ON balance_snapshot_sets;
CREATE TRIGGER prevent_snapshot_set_delete BEFORE DELETE ON balance_snapshot_sets
    FOR EACH ROW EXECUTE FUNCTION prevent_row_mutation();
DROP TRIGGER IF EXISTS prevent_snapshot_line_update ON balance_snapshot_lines;
CREATE TRIGGER prevent_snapshot_line_update BEFORE UPDATE ON balance_snapshot_lines
    FOR EACH ROW EXECUTE FUNCTION prevent_row_mutation();
DROP TRIGGER IF EXISTS prevent_snapshot_line_delete ON balance_snapshot_lines;
CREATE TRIGGER prevent_snapshot_line_delete BEFORE DELETE ON balance_snapshot_lines
    FOR EACH ROW EXECUTE FUNCTION prevent_row_mutation();

COMMIT;
