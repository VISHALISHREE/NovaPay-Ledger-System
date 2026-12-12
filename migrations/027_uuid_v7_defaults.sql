-- 027: UUID version 7 for new identifiers (spec A2.3 "UUID v7 -- time-sortable"; closes deviation D1 for NEW rows).
--
-- What: adds uuid_generate_v7() (RFC 9562: 48-bit Unix-ms timestamp + random) and makes it the column DEFAULT of
-- every generated uuid key. PostgreSQL 16 has no built-in uuidv7(), so the function is implemented in SQL.
-- The application generates the same kind of id in Python (app/utils/uuid7.py) so ids are time-ordered whether
-- they are produced by the app or by the database default.
--
-- Safety: ALTER COLUMN ... SET DEFAULT is metadata-only (no table rewrite, no long lock beyond a brief
-- ACCESS EXCLUSIVE catalog update), additive and online. Existing rows keep their version-4 ids: they are part
-- of the hash chain and are NEVER rewritten. Nothing touches ledger rows, hashes or chain positions.
--
-- Rollback (safe, instant): ALTER COLUMN ... SET DEFAULT gen_random_uuid() on each column below, then
-- DROP FUNCTION uuid_generate_v7(). New v7 ids already written stay valid uuids and need no change.

SET LOCAL lock_timeout = '5s';

CREATE OR REPLACE FUNCTION uuid_generate_v7() RETURNS uuid
LANGUAGE plpgsql VOLATILE AS $$
DECLARE
    ts_ms bigint := floor(extract(epoch FROM clock_timestamp()) * 1000)::bigint;
    raw   bytea  := uuid_send(gen_random_uuid());           -- random bytes, version 4 + RFC variant already set
BEGIN
    -- first 6 bytes = timestamp; then flip version nibble 0100 -> 0111 (bits 52 and 53 of the bytea)
    raw := overlay(raw PLACING substring(int8send(ts_ms) FROM 3) FROM 1 FOR 6);
    raw := set_bit(set_bit(raw, 52, 1), 53, 1);
    RETURN encode(raw, 'hex')::uuid;
END
$$;

COMMENT ON FUNCTION uuid_generate_v7() IS 'RFC 9562 UUID version 7 (time-sortable). Used as DEFAULT for new ids.';

ALTER TABLE journal_transactions      ALTER COLUMN journal_id  SET DEFAULT uuid_generate_v7();
ALTER TABLE ledger_entries            ALTER COLUMN entry_id    SET DEFAULT uuid_generate_v7();
ALTER TABLE exchange_rate_snapshots   ALTER COLUMN snapshot_id SET DEFAULT uuid_generate_v7();
ALTER TABLE balance_snapshot_sets     ALTER COLUMN snapshot_id SET DEFAULT uuid_generate_v7();
ALTER TABLE archive_manifests         ALTER COLUMN manifest_id SET DEFAULT uuid_generate_v7();
ALTER TABLE archive_cold_exports      ALTER COLUMN export_id   SET DEFAULT uuid_generate_v7();
ALTER TABLE chain_gap_acknowledgements ALTER COLUMN ack_id     SET DEFAULT uuid_generate_v7();
