# Incident 014: four-hour outage for a schema migration

**Source:** PDF Part B3 (p.31), Day 14 (p.55). **Status:** approach implemented; live evidence for **one** online migration.

## The incident (from the card)
A maintenance window required a 4-hour outage; every transaction failed. Required response: a zero-downtime migration
strategy using online DDL only. Strategy details: ADR-004.

## Design response (implemented)
* Versioned, ordered, checksummed migrations (`scripts/migrate.py`, `schema_migrations`); applied files cannot be edited.
* Hot-table DDL is written to be non-blocking: `SET LOCAL lock_timeout` (3-5 s) so a migration fails fast instead of
  queueing behind traffic (015, 017, 018, 019, 020); additive nullable columns (015 `journal_transactions.request_id`);
  `CREATE INDEX CONCURRENTLY` under the `-- migrate: no-transaction` marker (020).
* The runner refuses a misplaced marker (it was once silently ignored, which broke 020 on first try, see below).
* Rollback text per migration: `docs/migrations.md` inventory and `migrate.py rollback-info`.

## Evidence (measured, one run, small scale)
`scripts/load_during_event.py`: 6 threads, mixed deposits/balance/statements, 60 s, migration 020 applied at t = 20 s.
Raw result: `docs/benchmarks/zero_downtime_demo.json`.

| Phase | Requests | Errors | p50 / p95 / p99 (ms) |
|---|---:|---:|---|
| before | 496 | 0 | 172 / 738 / 1022 |
| during (2.94 s) | 65 | 0 | 99 / 823 / 912 |
| after | 955 | 0 | 139 / 669 / 819 |

Tests: `test_migrations_stage8.py` (ordering, checksums, clean build, idempotent re-run, marker placement, no destructive
statements against the ledger).

## Honest limits
* The original live-traffic proof covered migration 020 (index) on about 500,000 synthetic entries, one run. **Update (Phase 3):** an additive
  column (migration 036, nullable `ADD COLUMN` on `journal_transactions`) was also applied under continuous load: 0 failed of 1,755 requests
  with the Python load script and 0 failed of 1,100 with k6 (`docs/performance.md` 3.1-3.2). Each is one run on small data; none proves zero
  downtime for other statements or at production scale.
* Migration 019 (constraint `NOT VALID` then `VALIDATE` in one transaction) is a short-lock change, **not** online; its header
  was corrected after an early draft wrongly claimed otherwise (disclosed in `docs/migrations.md`).
* The PDF names `007_add_new_column_online.sql` and `tests/load/migration-during-load.test.js`. Ours are
  `015_add_journal_request_id.sql` and a standalone script, not an automated test.
* Early attempts failed: the runner ignored a marker beyond line 10 (020 failed "cannot run inside a transaction block"),
  and Docker's 64 MB `/dev/shm` produced HTTP 500s in every phase (fixed by `shm_size: 256mb`). Both are in `docs/performance.md`.
