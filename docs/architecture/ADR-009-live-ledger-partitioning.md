# ADR-009: Native monthly partitioning of the live ledger

**Status:** Accepted and implemented (Phase 1, migration `030_partition_ledger_entries.sql`); **not applied to the main `novapay` database** (that is the owner's decision; see "Rollout").
**Supersedes:** the "live ledger is not partitioned" decision in ADR-003 (deviation D3).
**Specification:** A7.2 (`PARTITION BY RANGE (effective_date)`, one partition per month).

## Context

ADR-003 declined to partition `ledger_entries` because PostgreSQL requires every unique constraint on a partitioned table to contain the
partition key. Two global guarantees depend on uniqueness that does **not** contain `effective_date`:

* `UNIQUE (chain_position)` - the total order of the hash chain;
* `UNIQUE (idempotency_key)` - exactly-once posting at the ledger level.

Dropping either is not acceptable. The specification, however, makes native partitioning a requirement, and a ledger that cannot be
partitioned cannot prune date-range queries or detach old months cheaply.

## Decision

1. `ledger_entries` becomes a native range-partitioned table: `PARTITION BY RANGE (effective_date)`, monthly partitions
   `ledger_entries_YYYY_MM` from the month of the earliest existing entry (the current month on an empty ledger) up to 12 months ahead, plus a
   `DEFAULT` partition so that an unexpected `effective_date` can never make a posting fail. The primary key becomes `(entry_id, effective_date)`.
   The set is deliberately small: every extra partition adds planning/scan overhead to queries that date pruning cannot help.
2. The two global uniqueness guarantees move to a small **non-partitioned guard table**, `ledger_chain_guard (chain_position PK,
   idempotency_key UNIQUE)`, written by a `BEFORE INSERT` trigger **in the same transaction** as every ledger entry. The constraints keep
   their original names (`ledger_entries_chain_position_unique`, `ledger_entries_idempotency_key_key`), so a violation raises the same
   SQLSTATE 23505 and names the same constraint as before; no application code changed. The guard is itself append-only.
3. The immutability triggers (`prevent_ledger_update`, `prevent_ledger_delete`) keep their names and are cloned onto every partition. An
   `UPDATE` that would move a row between partitions is rejected by the same trigger.
4. `ensure_ledger_entries_partition(year, month)` creates a month on demand; `scripts/manage_partitions.py create` (and
   `archive_service.create_partitions`) now creates the live partitions together with the warm-archive ones; the health endpoint reports
   `partitions.live_ledger` (missing current/next month, rows in the DEFAULT partition) and turns `WARN` when a month is missing.
5. The old table is **kept** as `ledger_entries_pre_partition` (immutable, triggers intact) as the verified source and the rollback copy.
   It is never dropped by a migration.

## What the migration proves about itself

One transaction. After copying every row (all values identical, hashes **not** recomputed) it compares row count, `sum/min/max(chain_position)`
and an aggregate hash of `entry_id || hash || previous_hash || amount` between the old and new tables and between the guard and the
table, and `RAISE`s if anything differs, which rolls the whole migration back. A second run is refused (guard: already partitioned).

## Consequences

* Date-range queries are pruned to the relevant month (tested with `EXPLAIN`); old months can be detached without a table rewrite.
* Every insert now also inserts one row into `ledger_chain_guard` (one extra index insert). Measured A/B on the development machine the
  posting latency is unchanged (42.9 ms vs 42.8 ms per posting, docs/performance.md). **Queries that cannot be pruned by date touch every partition**:
  one (the closure loan check) became 19x slower and was rewritten; more may exist, so `EXPLAIN` slow queries after partitioning a large ledger. The parent's
  statistics are not maintained by autovacuum: the migration runs `ANALYZE ledger_entries`, and an operator should repeat it after bulk loads.
* The partition set must be extended before it runs out (`manage_partitions.py create --months-ahead 6`, monthly). If it is not, entries
  fall into `ledger_entries_default`, nothing fails, and the health check warns; a month cannot be created while the DEFAULT partition holds rows for it
  (move them first, documented in docs/archival.md).
* `ledger_entries_with_status` is dropped and recreated with the same definition (a view cannot follow a renamed table).
* TRUNCATE of the ledger is, as before, not blocked by a trigger (see the "known limits" list).

## Online procedure for a large ledger (expand / contract)

The migration copies inside one transaction, so it is online only while the ledger is small. The live database has **0 ledger rows**, so it is
instant there. For a populated production ledger: (1) create the partitioned table and guard under new names; (2) install a trigger that
dual-writes new entries; (3) backfill history in `chain_position` batches, verifying each batch with `scripts/verify_hashes.py`; (4) take a
short lock, compare, swap names, recreate the view; (5) keep the old table until the next verified backup. Never recompute a hash.

## Rollback

Documented in the header of migration 030 and **exercised by `tests/integration/test_partitioning_phase1.py`** on a throw-away database: while
`ledger_entries_pre_partition` exists, copy back any entries posted after the migration (hashes unchanged), verify counts and the chain, drop the
partitioned copy and the guard, rename the frozen table and its constraints back, recreate the indexes and the view. Verified result: identical
rows, positions and hashes, chain VERIFIED.

## Rollout (for the project owner)

Migrations 021-036 are pending on the main `novapay` database (it is at 020 with 0 ledger rows). Back up first, run
`python scripts/migrate.py up`, then `python scripts/manage_partitions.py create --months-ahead 6` and `python scripts/verify_hashes.py`.
