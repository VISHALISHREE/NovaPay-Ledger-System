-- 015: online column addition - journal_transactions.request_id.
-- Links each journal to the X-Request-ID that created it, so a transaction can be
-- traced from the API/audit log into the ledger (spec A9, request tracing).
--
-- Zero-downtime properties: ADD COLUMN of a NULLable column without a default is
-- a catalog-only change in PostgreSQL 11+ (no table rewrite, brief metadata lock);
-- existing rows stay NULL; old application versions that do not set the column
-- keep working (backward compatible).
--
-- Rollback (safe, no financial data in the column):
--   ALTER TABLE journal_transactions DROP COLUMN request_id;

BEGIN;
SET LOCAL lock_timeout = '3s';
ALTER TABLE journal_transactions ADD COLUMN IF NOT EXISTS request_id VARCHAR(64);
COMMIT;
