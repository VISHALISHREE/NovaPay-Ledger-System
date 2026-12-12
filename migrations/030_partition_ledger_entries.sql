-- 030: native monthly range partitioning of the LIVE ledger (spec A7.2: "PARTITION BY RANGE (effective_date)",
--      one partition per month). Closes deviation D3 / ADR-003 "live ledger not partitioned" (see ADR-009).
--
-- THE CONSTRAINT AND HOW IT IS HANDLED. PostgreSQL requires every UNIQUE/PRIMARY KEY on a partitioned table to contain the
-- partition key, so UNIQUE (chain_position) and UNIQUE (idempotency_key) - the global guarantees the hash chain and
-- exactly-once posting depend on - cannot stay on the table itself. They move to a small NON-partitioned guard table,
-- ledger_chain_guard, written by a BEFORE INSERT trigger in the SAME transaction as every entry. The constraints keep their
-- original NAMES (ledger_entries_chain_position_unique, ledger_entries_idempotency_key_key), so a duplicate raises the same
-- SQLSTATE 23505 naming the same constraint. The entry primary key becomes (entry_id, effective_date).
--
-- WHAT THE MIGRATION DOES (one transaction; any failure rolls everything back):
--   1. refuses to run twice (aborts if ledger_entries is already partitioned);
--   2. drops the read-only view ledger_entries_with_status (recreated at the end, identical definition);
--   3. renames the existing table to ledger_entries_pre_partition and its constraints out of the way. It is KEPT, with its
--      immutability triggers, as the verified source and as the rollback copy - it is never dropped or truncated here;
--   4. creates the partitioned ledger_entries (same columns), monthly partitions from the month of the EARLIEST existing entry (or the
--      current month on an empty ledger) up to 12 months ahead, and a DEFAULT partition (so an unexpected effective_date can never make
--      a posting fail), plus ensure_ledger_entries_partition(year, month). Every extra partition adds planning/scan overhead to queries
--      that cannot be pruned by date, so the set is kept as small as the data allows and is extended monthly by
--      scripts/manage_partitions.py create (see ADR-009);
--   5. copies every row with identical values (entry_id, hash, previous_hash, chain_position, effective_date, ...): hashes are
--      NOT recomputed and do not change; then proves it (row count, sum/min/max of chain_position, aggregate hash of
--      entry_id||hash) and RAISES if anything differs;
--   6. recreates indexes, the immutability triggers (prevent_ledger_update / prevent_ledger_delete) and the guard trigger,
--      repositions the identity sequence, recreates the view.
--
-- ZERO-DOWNTIME NOTE: step 3 takes a brief ACCESS EXCLUSIVE lock and step 5 copies the data inside the transaction, so the
-- migration is ONLINE only while the ledger is small. For a large ledger use the expand/contract procedure in ADR-009 (build the
-- partitioned table beside the old one, dual-write, backfill in batches, switch in a short lock). The live database has 0 ledger
-- rows, so applying this migration there is instant. TRUNCATE of the ledger is, as before, not blocked by a trigger.
--
-- Rollback (documented and exercised by tests/test_partitioning_phase1.py on a throw-away database), in ONE transaction:
--   1. DROP VIEW ledger_entries_with_status;
--   2. copy back every entry posted after the migration:
--        INSERT INTO ledger_entries_pre_partition SELECT <all columns> FROM ledger_entries
--         WHERE chain_position > (SELECT max(chain_position) FROM ledger_entries_pre_partition) ORDER BY chain_position;
--      then compare counts and the chain (scripts/verify_hashes.py) BEFORE continuing; hashes are copied, never recomputed;
--   3. remove the partitioned copy and its guard (only after step 2 is verified):
--        the partitioned ledger_entries table and ledger_chain_guard (these hold only copies; the frozen source is intact);
--   4. ALTER TABLE ledger_entries_pre_partition RENAME TO ledger_entries; rename ledger_entries_pre_pkey,
--      ledger_entries_pre_chain_position_unique, ledger_entries_pre_idempotency_key_key and the sequence back;
--      recreate the idx_ledger_* indexes of migrations 002/004/020 and the view of migration 021.
-- This migration is therefore reversible without data loss while ledger_entries_pre_partition still exists. Never rewrite
-- or recompute a hash. Drop ledger_entries_pre_partition only after an operator has verified the partitioned ledger and
-- taken a backup (it is not dropped by any migration).

SET LOCAL lock_timeout = '10s';

DO $$
BEGIN
    IF (SELECT relkind FROM pg_class WHERE oid = 'public.ledger_entries'::regclass) = 'p' THEN
        RAISE EXCEPTION 'ledger_entries is already partitioned; refusing to run 030 twice';
    END IF;
END $$;

DROP VIEW IF EXISTS ledger_entries_with_status;

LOCK TABLE ledger_entries IN ACCESS EXCLUSIVE MODE;

ALTER TABLE ledger_entries RENAME TO ledger_entries_pre_partition;
ALTER TABLE ledger_entries_pre_partition RENAME CONSTRAINT ledger_entries_pkey TO ledger_entries_pre_pkey;
ALTER TABLE ledger_entries_pre_partition RENAME CONSTRAINT ledger_entries_chain_position_unique TO ledger_entries_pre_chain_position_unique;
ALTER TABLE ledger_entries_pre_partition RENAME CONSTRAINT ledger_entries_idempotency_key_key TO ledger_entries_pre_idempotency_key_key;
ALTER SEQUENCE ledger_entries_chain_position_seq RENAME TO ledger_entries_pre_chain_position_seq;
DROP INDEX idx_ledger_account_effective_chain;
DROP INDEX idx_ledger_account_id;
DROP INDEX idx_ledger_currency;
DROP INDEX idx_ledger_customer_account_meta;
DROP INDEX idx_ledger_effective_date;
DROP INDEX idx_ledger_journal_id;

CREATE TABLE ledger_entries (
    entry_id        UUID                     NOT NULL DEFAULT uuid_generate_v7(),
    journal_id      UUID                     NOT NULL REFERENCES journal_transactions (journal_id),
    account_id      BIGINT                   NOT NULL REFERENCES financial_accounts (id),
    entry_type      VARCHAR(10)              NOT NULL,
    amount          NUMERIC(19,4)            NOT NULL,
    currency        CHAR(3)                  NOT NULL,
    effective_date  TIMESTAMPTZ              NOT NULL,
    posted_at       TIMESTAMPTZ              NOT NULL DEFAULT now(),
    created_by      VARCHAR(100)             NOT NULL,
    reference_type  VARCHAR(50),
    reference_id    UUID,
    narrative       TEXT,
    hash            CHAR(64),
    previous_hash   CHAR(64),
    metadata        JSONB                    NOT NULL DEFAULT '{}'::jsonb,
    created_at      TIMESTAMPTZ              NOT NULL DEFAULT now(),
    chain_position  BIGINT                   GENERATED BY DEFAULT AS IDENTITY,
    idempotency_key VARCHAR(255)             NOT NULL,
    CONSTRAINT ledger_entries_pkey PRIMARY KEY (entry_id, effective_date),
    CONSTRAINT ledger_entries_amount_check CHECK (amount > 0),
    CONSTRAINT ledger_entries_entry_type_check CHECK (entry_type IN ('DEBIT', 'CREDIT'))
) PARTITION BY RANGE (effective_date);

CREATE TABLE ledger_entries_default PARTITION OF ledger_entries DEFAULT;

CREATE OR REPLACE FUNCTION ensure_ledger_entries_partition(p_year integer, p_month integer) RETURNS text
LANGUAGE plpgsql AS $$
DECLARE
    start_d date := make_date(p_year, p_month, 1);
    name    text := format('ledger_entries_%s_%s', p_year, lpad(p_month::text, 2, '0'));
BEGIN
    IF to_regclass(name) IS NULL THEN
        EXECUTE format('CREATE TABLE %I PARTITION OF ledger_entries FOR VALUES FROM (%L) TO (%L)',
                       name, start_d::text || ' 00:00:00+00', (start_d + interval '1 month')::date::text || ' 00:00:00+00');
    END IF;
    RETURN name;
END $$;

DO $$
DECLARE
    first_month date := date_trunc('month', LEAST(COALESCE((SELECT min(effective_date) FROM ledger_entries_pre_partition), now()), now()))::date;
    last_month  date := (date_trunc('month', now()) + interval '12 months')::date;
    d date := first_month;
BEGIN
    WHILE d <= last_month LOOP
        PERFORM ensure_ledger_entries_partition(EXTRACT(year FROM d)::int, EXTRACT(month FROM d)::int);
        d := (d + interval '1 month')::date;
    END LOOP;
END $$;

-- global uniqueness guard (see header). Same constraint names as before.
CREATE TABLE ledger_chain_guard (
    chain_position  BIGINT       NOT NULL,
    idempotency_key VARCHAR(255) NOT NULL,
    CONSTRAINT ledger_entries_chain_position_unique PRIMARY KEY (chain_position),
    CONSTRAINT ledger_entries_idempotency_key_key UNIQUE (idempotency_key)
);

-- copy: values are identical, nothing is recomputed
INSERT INTO ledger_entries (entry_id, journal_id, account_id, entry_type, amount, currency, effective_date, posted_at, created_by,
                            reference_type, reference_id, narrative, hash, previous_hash, metadata, created_at, chain_position,
                            idempotency_key)
SELECT entry_id, journal_id, account_id, entry_type, amount, currency, effective_date, posted_at, created_by,
       reference_type, reference_id, narrative, hash, previous_hash, metadata, created_at, chain_position, idempotency_key
FROM ledger_entries_pre_partition ORDER BY chain_position;

INSERT INTO ledger_chain_guard (chain_position, idempotency_key)
SELECT chain_position, idempotency_key FROM ledger_entries_pre_partition ORDER BY chain_position;

-- proof of an exact copy; any difference aborts (and rolls back) the whole migration
DO $$
DECLARE o record; n record; g bigint;
BEGIN
    SELECT count(*) AS c, COALESCE(sum(chain_position), 0) AS s, COALESCE(min(chain_position), 0) AS lo, COALESCE(max(chain_position), 0) AS hi,
           COALESCE(sum(hashtextextended(entry_id::text || COALESCE(hash, '') || COALESCE(previous_hash, '') || amount::text, 0)::numeric), 0) AS h
      INTO o FROM ledger_entries_pre_partition;
    SELECT count(*) AS c, COALESCE(sum(chain_position), 0) AS s, COALESCE(min(chain_position), 0) AS lo, COALESCE(max(chain_position), 0) AS hi,
           COALESCE(sum(hashtextextended(entry_id::text || COALESCE(hash, '') || COALESCE(previous_hash, '') || amount::text, 0)::numeric), 0) AS h
      INTO n FROM ledger_entries;
    SELECT count(*) INTO g FROM ledger_chain_guard;
    IF o.c IS DISTINCT FROM n.c OR o.s IS DISTINCT FROM n.s OR o.lo IS DISTINCT FROM n.lo OR o.hi IS DISTINCT FROM n.hi
       OR o.h IS DISTINCT FROM n.h OR g <> o.c THEN
        RAISE EXCEPTION 'ledger partition copy verification FAILED (old: % rows / new: % rows / guard: % rows)', o.c, n.c, g;
    END IF;
END $$;

-- indexes (propagate to every partition)
CREATE INDEX idx_ledger_account_effective_chain ON ledger_entries (account_id, effective_date, chain_position)
    INCLUDE (entry_type, amount, journal_id);
CREATE INDEX idx_ledger_account_id ON ledger_entries (account_id);
CREATE INDEX idx_ledger_currency ON ledger_entries (currency);
CREATE INDEX idx_ledger_customer_account_meta ON ledger_entries ((metadata ->> 'customer_account_id'))
    WHERE metadata ? 'customer_account_id';
CREATE INDEX idx_ledger_effective_date ON ledger_entries (effective_date);
CREATE INDEX idx_ledger_journal_id ON ledger_entries (journal_id);
CREATE INDEX idx_ledger_chain_position ON ledger_entries (chain_position);
CREATE INDEX idx_ledger_reference_id ON ledger_entries (reference_id) WHERE reference_id IS NOT NULL;

-- immutability triggers: same function and names as before; cloned onto every partition
CREATE TRIGGER prevent_ledger_update BEFORE UPDATE ON ledger_entries FOR EACH ROW EXECUTE FUNCTION prevent_ledger_mutation();
CREATE TRIGGER prevent_ledger_delete BEFORE DELETE ON ledger_entries FOR EACH ROW EXECUTE FUNCTION prevent_ledger_mutation();

CREATE OR REPLACE FUNCTION ledger_entries_guard_insert() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO ledger_chain_guard (chain_position, idempotency_key) VALUES (NEW.chain_position, NEW.idempotency_key);
    RETURN NEW;
END $$;
CREATE TRIGGER ledger_entries_guard BEFORE INSERT ON ledger_entries FOR EACH ROW EXECUTE FUNCTION ledger_entries_guard_insert();
CREATE TRIGGER prevent_chain_guard_update BEFORE UPDATE ON ledger_chain_guard FOR EACH ROW EXECUTE FUNCTION prevent_row_mutation();
CREATE TRIGGER prevent_chain_guard_delete BEFORE DELETE ON ledger_chain_guard FOR EACH ROW EXECUTE FUNCTION prevent_row_mutation();

-- identity continues after the highest copied position (chain positions are allocated by the application under the chain
-- lock; this only keeps the sequence consistent for any default-valued insert)
SELECT setval(pg_get_serial_sequence('ledger_entries', 'chain_position'),
              GREATEST((SELECT COALESCE(max(chain_position), 0) FROM ledger_chain_guard), 1),
              (SELECT count(*) > 0 FROM ledger_chain_guard));

-- statistics for the partitioned parent are NOT collected by autovacuum; do it once now (and after bulk loads)
ANALYZE ledger_entries;

CREATE OR REPLACE VIEW ledger_entries_with_status AS
SELECT le.*,
       CASE WHEN EXISTS (
                SELECT 1
                FROM journal_transactions rv
                WHERE rv.reference_id = le.journal_id
                  AND rv.transaction_type = 'REVERSAL'
                  AND rv.status = 'POSTED')
            THEN 'REVERSED'
            ELSE 'POSTED'
       END::varchar(20) AS status
FROM ledger_entries le;
