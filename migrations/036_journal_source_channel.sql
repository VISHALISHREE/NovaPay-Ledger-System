-- 036: nullable `source_channel` on journal_transactions (Day 14 acceptance: "a new column is added while the API serves traffic,
-- with zero failed requests"; online-migration technique documented in docs/migrations.md).
--
-- Expand step of expand/contract: a NULLABLE column with NO default is a catalogue-only change in PostgreSQL 16 (no table rewrite, no
-- scan); it needs a momentary ACCESS EXCLUSIVE lock, bounded by lock_timeout so a long transaction makes the migration fail fast and
-- retry instead of queueing every request behind it. Application code does not read or write the column yet (a later release may
-- record the originating channel: API / BATCH / SCHEDULER). The measured run under load is in docs/performance.md section 3.
-- No ledger entry, hash or chain position is touched.
--
-- Rollback: ALTER TABLE journal_transactions DROP COLUMN source_channel;   (loses nothing the application depends on)

BEGIN;
SET LOCAL lock_timeout = '3s';
ALTER TABLE journal_transactions ADD COLUMN IF NOT EXISTS source_channel VARCHAR(20);
COMMENT ON COLUMN journal_transactions.source_channel IS 'Originating channel (API, BATCH, SCHEDULER); NULL = not recorded. Added online by migration 036.';
COMMIT;
