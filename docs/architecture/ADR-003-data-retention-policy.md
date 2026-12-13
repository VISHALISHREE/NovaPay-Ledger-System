# ADR-003: Ledger partitioning, retention tiers and archival

Status: accepted (Stage 8). Evidence: `tests/integration/test_archival_stage8.py` (30 tests),
migrations 013-014, `scripts/manage_partitions.py`, `scripts/archive_partition.py`.

## 1. Gap analysis (state found at the start of Stage 8)

| Area | Found | Gap | Resolution |
|---|---|---|---|
| Partitioning | `ledger_entries` is one plain table | Required by the brief | Not converted - see section 2; warm-archive partitions instead |
| Retention / archival | none | Hot/warm/cold tiers, verification, recovery | Migrations 013/014, `archive_service`, two CLIs |
| Migrations | 001-012, `scripts/migrate.py` with checksums | No online (no-transaction) migrations; no rollback lookup; 001-004, 006 undocumented rollback | `-- migrate: no-transaction`, `rollback-info`, `docs/migrations.md` |
| Schema drift | legacy DBs had `journal_transactions_status_check`; migrations did not | clean-built DB lacked the guard | migration 019 (found by the clean-database test) |
| Pooling / timeouts | SQLAlchemy defaults, no connect timeout | CLIs hung on an unreachable DB | `NOVAPAY_DB_CONNECT_TIMEOUT` (app and migrate.py) |
| Lock contention | FK checks on derived tables | Deadlock between snapshots/archive and posting | migration 017 |
| Chain positions | `GENERATED ALWAYS AS IDENTITY` | Rollbacks burn positions, breaking verification | migration 018 |
| Auth | `X-User-Id` header | Not production authentication | JWT mode + production guards (`app/auth.py`) |
| Deployment | DB published on all interfaces; container runs as root; no health check | | loopback binding, non-root user, HEALTHCHECK, `/api/v1/health` |
| Observability | no request correlation | | request id stored on `journal_transactions.request_id` (migration 015) |

## 2. Decision: do NOT partition the hot `ledger_entries` table

PostgreSQL requires every unique constraint on a partitioned table to include the partition
key. The live table depends on constraints that are global by design:

* `UNIQUE(chain_position)` - the hash chain's total order. Partitioned by `effective_date`
  it could only be unique per `(chain_position, effective_date)`, i.e. the database could no
  longer refuse a duplicate position.
* `UNIQUE(idempotency_key)` - the ledger-level double-posting guard (ADR-005). Same problem.
* The chain authority is one row (`ledger_chain_state`) locked `FOR UPDATE`; partitioning
  does not reduce that serialisation point, so it would add risk without a write-throughput gain.
* Converting means rewriting every row into new partitions, with immutability triggers
  disabled or re-created and a long exclusive lock. That conflicts with "never disable
  immutability triggers" and cannot be done with zero downtime.

**Alternative implemented (warm tier):** `ledger_entries_archive`, partitioned by month on
`effective_date` (UTC bounds), filled by *copying* closed months. Hot rows are never deleted.
The archive's uniqueness is `(chain_position, effective_date)`, which is acceptable because the
hot table remains the authority and `verify_archive` checks every archived row against it.

Trade-off accepted: hot-table queries over very long ranges stay single-table; they rely on
indexes (see `docs/performance.md`). If volume ever demands a partitioned hot table, the safe
route is a new table + dual-write + cut-over migration, not an in-place conversion.

## 3. Tiers

| Tier | Age (as_of - effective_date) | Where | Rules |
|---|---|---|---|
| HOT | 0-90 days | `ledger_entries` | the only place new entries are written; archiving refused (TXN_4300) |
| WARM | 90 days - 7 years | hot table **and** verified copy in `ledger_entries_archive` | copy must pass `verify_archive` or it is discarded (TXN_4301) |
| COLD | > 7 years | deterministic gzip CSV (default) or optional Parquet + sidecar manifest (`archive_cold_exports`) | partition may be *detached* (never dropped) only when manifested and exported |
| Purge | > 10 years (`MIN_RETENTION_YEARS`) | nothing automatic | `purge-report` lists candidates; deletion is a human, audited, out-of-band decision |

Tier boundaries are injectable (`--as-of`) so they are testable without waiting years.

## 4. What archive verification proves

Row count equals manifest; content digest equals manifest; hot and archive agree both ways
(`EXCEPT` in each direction); every archived row's hash recomputes from its own fields
(canonical or legacy format); and each row's `previous_hash` equals the hash of the preceding
entry (or the entry before an operator-acknowledged gap, see ADR-003 section 6). Archive,
manifest and export tables are append-only (`prevent_row_mutation`).

## 5. Partition management

Partitions are created in advance by `migrations/014` (2025-2027) and afterwards by
`python scripts/manage_partitions.py create --months-ahead 6` (idempotent; also called by
`ensure_partition` before archiving). `status` and `/api/v1/health` report coverage so a
missing future partition is visible before it matters. Add the `create` command to a monthly
scheduler (cron, Kubernetes CronJob or the deployment platform's equivalent).

## 6. Chain-position gaps (migration 018)

Positions are allocated from `ledger_chain_state.last_position + 1` under its row lock, so a
rollback undoes the allocation. One historical gap (26226-26227, `novapay_test` only; caused by
deadlock-victim rollbacks before the fix) cannot be repaired without rewriting history, so it is
recorded in the append-only `chain_gap_acknowledgements` table by
`scripts/acknowledge_chain_gap.py`, which first proves the entry after the gap links to the entry
before it. The verifier accepts only an exactly matching range; any other gap still fails.

> **Update (Phase 1, 2026-12-12):** the decision *not to partition the live `ledger_entries` table* (D3) is **superseded by ADR-009**. Migration 030 partitions it natively by month and keeps the global uniqueness of `chain_position` / `idempotency_key` in a guard table; the warm-archive and cold tiers described here are unchanged.
