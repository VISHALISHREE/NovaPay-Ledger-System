-- 014: add the monthly archive partitions 2025-01 .. 2027-12 (36 partitions).
-- Later months are added by `python scripts/manage_partitions.py create`
-- (which calls the same ensure_ledger_archive_partition function), or by a new
-- migration of this shape. Idempotent.
--
-- Rollback (only while the partitions are empty):
--   DROP TABLE ledger_entries_archive_2025_01;  ... repeat per month, or
--   run: DO $$ DECLARE r record; BEGIN FOR r IN SELECT inhrelid::regclass AS t
--        FROM pg_inherits WHERE inhparent = 'ledger_entries_archive'::regclass
--        LOOP EXECUTE 'DROP TABLE ' || r.t; END LOOP; END $$;
-- A non-empty partition is detached (ALTER TABLE ... DETACH PARTITION), never dropped.

BEGIN;

SELECT ensure_ledger_archive_partition(make_date(y, m, 1))
FROM generate_series(2025, 2027) AS y, generate_series(1, 12) AS m;

COMMIT;
