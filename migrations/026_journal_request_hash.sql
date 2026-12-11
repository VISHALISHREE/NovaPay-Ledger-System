-- 026: persist the canonical ORIGINAL request hash on each journal transaction (P1 Step 2, crash recovery; ADR-008 Decision 4).
--
-- Why: the API stores the request identity (idempotency_keys.request_hash) in a bookkeeping transaction that is committed
-- LAST. If the worker dies after the journal committed but before the key row did, the key row is rolled back and the
-- request's identity is lost; recovery then had to rebuild and re-validate the request against current state. With the
-- hash stored on the journal itself, in the SAME transaction as the journal and its ledger entries, a retry can be matched
-- to an already-posted journal by identity alone, without rebuilding or re-running any state-dependent check.
--
-- What is stored: sha256 over the endpoint and the complete original request body (the same canonical_hash the idempotency
-- layer already computes), 64 lowercase hex characters. NOT the raw body.
--
-- Historical journals: request_hash stays NULL. The original request body of a journal that was posted before this
-- migration cannot be reconstructed reliably, so NOTHING is backfilled, and the trigger below makes a later backfill
-- (NULL -> value) impossible as well. The application treats NULL conservatively (see ADR-008).
--
-- Write-once: a BEFORE UPDATE OF request_hash trigger rejects any change (value -> other value, value -> NULL, NULL -> value).
-- Ordinary updates that do not name the column (for example DRAFT -> POSTED) do not fire it. The ledger, hash chain, chain
-- positions and every existing trigger are untouched; ledger_entries is not read or written by this migration.
--
-- Additive and idempotent: ADD COLUMN IF NOT EXISTS (metadata only, no table rewrite), the format CHECK is added NOT VALID so
-- existing rows are not scanned (it is enforced for every new or changed row), CREATE OR REPLACE FUNCTION, guarded
-- constraint and trigger creation. Code that does not know the column keeps working (it is nullable).
--
-- Deployment order: apply this migration BEFORE the application version that writes the column.
--
-- Rollback (loses only recovery metadata, no financial data; do not roll back while crash recovery relies on it):
--   DROP TRIGGER IF EXISTS prevent_journal_request_hash_update ON journal_transactions;
--   DROP FUNCTION IF EXISTS prevent_journal_request_hash_change();
--   ALTER TABLE journal_transactions DROP CONSTRAINT IF EXISTS ck_journal_request_hash_format;
--   ALTER TABLE journal_transactions DROP COLUMN IF EXISTS request_hash;

ALTER TABLE journal_transactions ADD COLUMN IF NOT EXISTS request_hash CHAR(64);

COMMENT ON COLUMN journal_transactions.request_hash IS
    'sha256 (hex) of the endpoint and complete original request body; write-once; NULL for journals posted before migration 026 (never backfilled). See ADR-008.';

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'ck_journal_request_hash_format'
                   AND conrelid = 'journal_transactions'::regclass) THEN
        ALTER TABLE journal_transactions
            ADD CONSTRAINT ck_journal_request_hash_format
            CHECK (request_hash IS NULL OR request_hash ~ '^[0-9a-f]{64}$') NOT VALID;
    END IF;
END
$$;

CREATE OR REPLACE FUNCTION prevent_journal_request_hash_change() RETURNS trigger LANGUAGE plpgsql AS $fn$
BEGIN
    IF NEW.request_hash IS DISTINCT FROM OLD.request_hash THEN
        RAISE EXCEPTION 'journal_transactions.request_hash is write-once: it is set when the journal is created and can never be changed, cleared or backfilled.';
    END IF;
    RETURN NEW;
END;
$fn$;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_trigger WHERE tgname = 'prevent_journal_request_hash_update'
                   AND tgrelid = 'journal_transactions'::regclass) THEN
        CREATE TRIGGER prevent_journal_request_hash_update BEFORE UPDATE OF request_hash ON journal_transactions
            FOR EACH ROW EXECUTE FUNCTION prevent_journal_request_hash_change();
    END IF;
END
$$;
