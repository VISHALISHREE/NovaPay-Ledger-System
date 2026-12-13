# Migration guide

**Status (2026-12-12, Phase 2):** 37 migration files are present: numbered migrations 001–036, plus `001a_create_journal_transactions.sql` (the highest migration number is 036; the file count is 37). Phase 2 added 035 (balance confirmations) and 036 (online nullable column); both were applied only to the isolated Phase 1 test database, never to `novapay`. Earlier text in this paragraph describing the 35-file Phase 1 state is kept as history. They were verified on a clean database and on an isolated Phase 1 database (35 applied, 0 pending); the 27-file state (001–026 plus 001a) was verified earlier on a clean clone. The main `novapay` database is at `020_index_account_statement_order.sql` - migrations 021-036 are pending there and are applied only when the project owner runs `migrate.py up` (or `docker compose up`, whose `migrate` service does the same). 021-029 and 031-034 are additive; **030 rebuilds `ledger_entries` as a partitioned table** (copy verified inside the migration, hashes unchanged, old table kept; ADR-009) - with 0 ledger rows on `novapay` it is instant. None of them rewrites a ledger row, hash or chain position.

Runner: `scripts/migrate.py` (stdlib + psycopg). Files in `migrations/` run in filename order.
Each applied file is recorded in `schema_migrations(filename, checksum)`; editing an applied
file is refused (`CHECKSUM_MISMATCH`), so **history is never rewritten - fix forward with a new file**.

```
python scripts/migrate.py status              # APPLIED / PENDING per file
python scripts/migrate.py up [--seed]         # apply pending files, in order
python scripts/migrate.py baseline <prefix>   # record files as applied without running (adopting a legacy DB)
python scripts/migrate.py rollback-info <prefix>   # print the documented rollback text of a file
```

`--seed` applies `seeds/*.sql` (system accounts first). Seeds are for new/dev databases.

## File conventions

* Transactional by default; a file carries its own `BEGIN/COMMIT`.
* `-- migrate: no-transaction` on its own line: the runner executes statements one by one in
  autocommit. Required for `CREATE INDEX CONCURRENTLY` and `VALIDATE CONSTRAINT` patterns.
* The `no-transaction` marker must be within the first 10 lines (the runner rejects it elsewhere).
* `SET LOCAL lock_timeout` in DDL on hot tables, so a migration fails fast instead of queueing behind
  (and blocking) live traffic.
* Rollback text lives in the file header. Where rollback would destroy financial data the header
  says **forward-only**.

## Inventory

| # | File | Effect | Rollback |
|---|---|---|---|
| 001 | create_accounts | `account_catalog`, `financial_accounts`, chart of accounts | **forward-only** once accounts are referenced; empty DB only: drop `financial_accounts`, `account_catalog` |
| 001a | create_journal_transactions | `journal_transactions` | empty DB only: `DROP TABLE journal_transactions` |
| 002 | create_ledger_entries | `ledger_entries` + 4 indexes | **forward-only** (dropping destroys the ledger) |
| 003 | immutability_triggers | `prevent_ledger_update/delete` | **never roll back** - removing them breaks the core invariant |
| 004 | hash_chain_order | `chain_position`, `ledger_chain_state` | **forward-only** (positions are part of verification) |
| 005 | ledger_idempotency_key | `ledger_entries.idempotency_key` + unique | header: empty/clean DBs only |
| 006 | reversal_protection | unique index preventing double reversal | `DROP INDEX` (safe, but re-opens double-reversal risk) |
| 007 | chart_of_accounts_gaps | extra catalog rows | header: only while unreferenced |
| 008 | idempotency_keys | request idempotency table | header: bookkeeping only |
| 009 | balance_snapshots | cache table | header: cache only |
| 010 | reference_data_tables | reference data | header |
| 011 | fx_tables | rates / FX | header: empty tables only |
| 012 | balance_snapshot_history | `balance_snapshot_sets/lines` | header: derived data only |
| 013 | ledger_archive | archive, manifest, cold-export tables + append-only triggers + `ensure_ledger_archive_partition()` | header: only if archive is empty (archived copies are re-creatable from hot) |
| 014 | archive_partitions_2025_2027 | 36 monthly partitions | header |
| 015 | journal_request_id | nullable `request_id` column (online `ADD COLUMN`) | `DROP COLUMN` (loses tracing only) |
| 016 | system_checks | health/reconciliation status table | `DROP TABLE` |
| 017 | drop_fk_locks_on_derived_tables | removes 3 FKs that deadlocked with posting | header (re-add as `NOT VALID`; note it re-introduces the lock hazard) |
| 018 | gapless_chain_position | identity `ALWAYS`->`BY DEFAULT`; gap acknowledgement table | header (restart sequence first) |
| 019 | journal_status_check_parity | `journal_transactions_status_check` (NOT VALID then VALIDATE, one transaction - a short lock, **not** online) | `DROP CONSTRAINT` |
| 020 | index_account_statement_order | `CREATE INDEX CONCURRENTLY` covering index for statements (online; measured in `docs/performance.md`) | `DROP INDEX CONCURRENTLY idx_ledger_account_effective_chain` |
| 021 | ledger_entries_with_status_view | read-only view `ledger_entries_with_status` adding a derived entry `status` (REVERSED / POSTED); no data change | `DROP VIEW ledger_entries_with_status` (safe) |
| 022 | idempotency_failure_class | `idempotency_keys.failure_class` (REJECTED / FAILED), `failure_class_backfilled`, check constraints; evidence-only backfill | header: drop the two constraints and columns (bookkeeping only) |
| 023 | idempotency_failure_retryable | `idempotency_keys.failure_retryable` + check; evidence-only backfill of TXN_4091 / TXN_5030 | header: drop constraint and column (bookkeeping only) |
| 024 | create_job_runs | `job_runs` register, `UNIQUE(job_name, run_date)` duplicate-execution guard (scheduler, ADR-008 Decision 3) | `DROP TABLE job_runs` (operational bookkeeping only) |
| 025 | job_run_events | append-only audit trail of operator retries (UPDATE/DELETE rejected by trigger) | header: `DROP TABLE job_run_events` + function (loses audit rows) |
| 026 | journal_request_hash | `journal_transactions.request_hash` (nullable CHAR(64), `NOT VALID` format CHECK) + write-once `BEFORE UPDATE OF request_hash` trigger; crash recovery (ADR-008 Decision 4); historical rows stay NULL | header: drop trigger, constraint, column (loses recovery metadata only) |
| 027 | uuid_v7_defaults | `uuid_generate_v7()` and `DEFAULT` of every generated uuid key (new rows get time-sortable v7 ids; old v4 ids untouched) | header: set the defaults back to `gen_random_uuid()`, drop the function (safe) |
| 028 | operations_resilience | `system_settings` (mode), `ops_alerts`, `quarantined_entries`, `payment_retry_queue`, `dead_letter_queue` | header: `DROP TABLE` the five tables (operational bookkeeping only) |
| 029 | lifecycle_and_reversals | `transaction_lifecycle_events` (append-only, NULL-safe transition CHECK) and `reversals` (UNIQUE (original, key)); backfills existing reversals | header: `DROP TABLE reversals, transaction_lifecycle_events` |
| 030 | partition_ledger_entries | native monthly range partitioning of the live ledger; `ledger_chain_guard` keeps global uniqueness; verified copy; old table kept as `ledger_entries_pre_partition` (ADR-009) | header: copy back newer rows, drop the partitioned copy, rename back (tested on a throw-away DB) |
| 031 | account_closure | `financial_accounts.closed_at`, status `CLOSING`, `pending_refunds`, `account_closures`, trigger refusing entries on CLOSED accounts | header: drop trigger/tables, restore the old CHECK, drop the column |
| 032 | remittance_lrs | `customer_profiles`, `lrs_transfers` (LRS counter), `remittance_receipts` | header: `DROP TABLE` the three tables (counter rebuildable from journals) |
| 033 | merchant_settlement | `settlement_runs`, `settlement_lines`, `settlement_items` | header: `DROP TABLE` the three tables |
| 034 | contra_account_types | CoA types CONTRA_ASSET / CONTRA_REVENUE, accounts 1090 and 4090 (+ system accounts) | header: delete the two catalog rows/accounts, restore the 5-value CHECK |
| 035 | balance_confirmations | append-only `balance_confirmations` and `confirmation_reviews` (signed third-party confirmations, maker-checker; Part C 3.2) | header: `DROP TABLE` both (empty tables only) |
| 036 | journal_source_channel | `journal_transactions.source_channel` nullable VARCHAR(20), no default (online `ADD COLUMN`, catalogue-only in PostgreSQL 16; Day 14 proof in `docs/performance.md` section 3) | `ALTER TABLE journal_transactions DROP COLUMN source_channel;` |

001-004 and 006 have no rollback text in their headers and cannot be edited (checksums); this table
is their rollback documentation. In practice rollback of 001-004 means restoring a backup
(see `docs/backup-recovery.md`), never dropping tables.

## Checksum incident (Stage 8, disclosed)

Migration 019 was corrected *after* being applied to `novapay_test` and to throwaway containers, but *before* it was
ever committed or applied to `novapay`: its first draft claimed to be online (and carried a no-transaction marker that
the runner ignored beyond line 10). Its stored checksum in `novapay_test.schema_migrations` was updated to the corrected
file (one deliberate UPDATE of bookkeeping, not ledger data). Verified at the time (historical, 21 files then existed; migrations 021-026 were added later and are applied to `novapay_test` only): all 21 files are tracked in
both `novapay` and `novapay_test` with checksums equal to the files on disk and to each other; git shows no migration
file with more than one commit (019 and 020 were each first committed in their final form).
Also: `006_reversal_protection` is recorded as *baselined* in `novapay_test` (recorded, not executed) but executed in
`novapay`; the resulting index exists in both. Rule: never edit an applied or committed migration again - add a new one.

## Zero-downtime practice (and what is and is not claimed)

Patterns used: additive nullable columns (015), a constraint added `NOT VALID` then validated (019; transactional, short lock),
catalog-only identity change (018), FK removal (017, brief lock), `CREATE INDEX CONCURRENTLY`
(see `docs/performance.md`), `lock_timeout` everywhere. A run under live load, with measured
errors and latency, is recorded in `docs/performance.md`; **no zero-downtime claim is made beyond
what that measurement shows.** Destructive or table-rewriting changes (type changes, partition
conversion) are *not* online and must use expand/contract: add new -> dual write -> backfill -> switch -> drop later.

## Testing migrations

* Clean build: run `up` against an empty ephemeral container
  (`docker run --rm -d -p 127.0.0.1:55432:5432 -e POSTGRES_PASSWORD=... postgres:16`), then compare
  schemas (columns, indexes, triggers, constraints) with the long-lived database. Stage 8 result (historical):
  19 migrations applied in order; second `up` applies nothing; schema identical (1363 objects) after 019.
* Existing databases: `status` then `up`; never `down -v`, never drop a database.
* `tests/integration/test_migrations_stage8.py`: static checks (ordering, rollback notes, no destructive ledger DDL, checksums) always run; the clean-build test runs when the docker CLI is present.
