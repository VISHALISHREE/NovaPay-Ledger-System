# ADR-004: Schema migration strategy

**Status:** Accepted (written retrospectively). Evidence: `scripts/migrate.py`, `docs/migrations.md`,
`tests/integration/test_migrations_stage8.py`, `docs/benchmarks/zero_downtime_demo.json`.

## Context
Incident card 14 (a 4-hour outage for a schema change) and PDF Day 14 require versioned migrations, at least 5-7 of them,
online DDL, a load test during a migration, and rollback notes for each.

## Decision
* Plain SQL files in `migrations/` (21 files at the time of writing, 001-020 plus 001a; 37 files now (001–036 plus 001a), see `docs/migrations.md`), applied in filename order by `scripts/migrate.py`, which
  records `(filename, checksum)` in `schema_migrations` and refuses to run if an applied file was edited (`CHECKSUM_MISMATCH`).
  History is fixed forward only.
* **Expand/contract**: add nullable columns, new tables and indexes first; never rename or drop in the same release as the
  code change. The ledger is immutable, so destructive changes against it are forbidden (a test scans new migrations).
* **Online DDL rules:** `SET LOCAL lock_timeout` on hot tables so a migration fails fast; `CREATE INDEX CONCURRENTLY` in files
  carrying `-- migrate: no-transaction` within the first 10 lines (the runner raises an error on a misplaced marker);
  constraints added `NOT VALID` then `VALIDATE`.
* **Rollback:** each file's header states a rollback or `forward-only`; `migrate.py rollback-info <prefix>` prints it. For
  migrations 001-004 and 006 (already immutable by checksum) the table in `docs/migrations.md` is the rollback record, and a
  real rollback means restoring from backup (`docs/backup-recovery.md`).
* Runner hardening: connect timeout (`NOVAPAY_DB_CONNECT_TIMEOUT`), idempotent re-run, `baseline` for adopting legacy databases.

## Alternatives
Alembic is pinned in `requirements.txt` since the initial commit but is not used by any code; the reason the custom runner was
built instead is not recorded in the project history. Hand-written SQL gives per-file control over locks and transactions, which
the online-DDL rules above rely on (a post-hoc benefit, not a documented selection criterion). Flyway/Liquibase were not evaluated.

## Evidence and limits
* *(Historical count at the time of writing; 37 files exist now (001–036 plus 001a), see `docs/migrations.md`.)* 21 files apply cleanly on an empty database and a second run is a no-op (`test_clean_database_builds_from_migrations_and_is_idempotent`).
* **Update (Phase 3):** live-traffic proof now covers migration 020 (index; 0 errors in 496 / 65 / 955 requests), migration 036 (nullable `ADD COLUMN` on `journal_transactions`; 0 failed of 1,755 requests, `docs/performance.md` 3.1) and a k6 run of 036 (0 failed of 1,100, section 3.2). Each is one run on small data. Migration 019 takes a short lock and is not online.
* The PDF's example name `007_add_new_column_online.sql` and `006_convert_to_partitioned_table.sql` do not exist; numbering differs
  (007 here is chart-of-accounts gaps; partitioning of the live table was deliberately not done, ADR-003).
* Migrations 013-014 create the monthly **archive** partitions, which satisfies the "add partition" example only for the archive tier.
