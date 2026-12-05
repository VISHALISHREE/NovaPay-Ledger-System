-- 005: ledger_entries.idempotency_key (+ UNIQUE).
--
-- Reconciliation migration: live databases already have this column (the
-- application writes "<journal key>:<line number>") but 002 never created it.
-- Idempotent: a no-op on databases that already have it.
--
-- Rollback (empty/clean databases only):
--   ALTER TABLE ledger_entries DROP CONSTRAINT ledger_entries_idempotency_key_key;
--   ALTER TABLE ledger_entries DROP COLUMN idempotency_key;

BEGIN;

ALTER TABLE ledger_entries
    ADD COLUMN IF NOT EXISTS idempotency_key VARCHAR(255) NOT NULL;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'ledger_entries'::regclass
          AND contype = 'u'
          AND conkey = ARRAY[(
              SELECT attnum FROM pg_attribute
              WHERE attrelid = 'ledger_entries'::regclass
                AND attname = 'idempotency_key')]
    ) THEN
        ALTER TABLE ledger_entries
            ADD CONSTRAINT ledger_entries_idempotency_key_key
            UNIQUE (idempotency_key);
    END IF;
END $$;

COMMIT;
