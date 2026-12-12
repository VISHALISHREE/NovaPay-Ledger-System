# Performance, stress and zero-downtime evidence (Stage 8)

All numbers below were measured on one developer machine (Windows 11, Docker Desktop, PostgreSQL 16 in a
container, API and load generator on the host). They show relative improvements and failure behaviour,
**not production capacity**. Raw data: `docs/benchmarks/`.

## 1. Stress tests (`backend/tests/test_stress_stage8.py`, real threads, full HTTP stack)

After every scenario the same battery runs: no 5xx, full hash-chain verification, balanced trial balance,
clean snapshot reconciliation, balance sheet A = L + E, anomaly report CLEAN, ADR-006 invariant (2001 liability =
customer wallets per currency), no negative wallets.

| Scenario | Result (measured) |
|---|---|
| 50 concurrent withdrawals against a wallet funded for 20 | exactly 20 succeeded, 30 rejected, final balance 0.0000; 1.95 s |
| 20 concurrent P2P into one wallet / ring of transfers | 1.19 s / 0.77 s; 0 deadlocks |
| Refund + reversal race, 32 jobs over 8 payments | 12 succeeded, 20 rejected (no double return); 1.21 s |
| Snapshot creation concurrent with posting | 12 distinct snapshots, all consistent; 4.55 s |
| 500 randomised mixed transactions (11 kinds, 8 workers) | 487 posted, 13 business-rule 422s, 0 errors; 21.06 s; 23.7 req/s; p50 205 ms, p95 967 ms, p99 1174 ms |
| **1000 randomised mixed transactions** | 990 posted, 10 business-rule 422s, **0 5xx**; 43.38 s; 23.1 req/s; p50 205 ms, p95 911 ms, p99 1191 ms; battery passed over 34,557 entries (3.1 s) |

Throughput is bounded by design: every posting serialises on the single `ledger_chain_state` row (the hash chain
is a total order). Expect ~20-25 postings/s on this setup; scale reads, not writers.

### Defects the stress tests found (all fixed with forward migrations/tests; none hidden)
1. Deadlock between snapshot/archive FK checks (`FOR KEY SHARE` on accounts) and posting -> migration 017.
2. `REWARD_POINTS_GRANT` wrote an FK row to an unlocked wallet -> `extra_lock_ids`, regression test.
3. Rolled-back postings burned identity values and left chain-position gaps -> migration 018 (positions
   allocated under the chain lock) + regression test. One historical gap in `novapay_test` (26226-26227) was
   acknowledged, not rewritten (ADR-003 section 6).
4. Postgres `could not resize shared memory segment` (HTTP 500) under parallel scans with Docker's 64 MB `/dev/shm`
   -> `shm_size: 256mb` in `docker-compose.yml`.

## 2. Query benchmarks (`scripts/benchmark_stage8.py`)

Disposable container, **500,000 synthetic ledger entries** (250,000 journals, 2,000 wallets; the liability account
SYS-2001 holds 250,000 entries). Synthetic rows have NULL hashes - this data is for query timing only. Median of 5
runs, milliseconds. "+index" = migration 020; "+rewrite" = page-local statement SQL.

| Query | Before | +index | +rewrite | Note |
|---|---:|---:|---:|---|
| Statement page 1, hot account (250k entries) | 314.9 | 284.1 | **140.8** | remaining cost = whole-range totals (count/sum) |
| Statement deep page (offset ~62k), hot account | 358.2 | 348.5 | 324.1 | cost grows with offset (O(offset)) |
| Statement page 1, ordinary wallet (~250 entries) | 11.9 | 24.4 | 13.2 | index run was noisier; no real change |
| Balance of hot account | 130.0 | 122.0 | 91.1 | |
| Trial balance | 9.9 | 7.1 | 3.8 | |
| Balance sheet | 361.6 | 377.3 | 308.3 | full aggregation; inherent O(entries) |
| Income statement | 94.5 | 90.8 | 79.0 | |
| Snapshot creation | see below | | | |

Honest reading: the index alone did **not** materially speed the existing statement query (it still windowed over
every row of the account); the gain came from reading only the requested page. The ordered `LIMIT 50` plan is an
index-only scan (verified with `EXPLAIN`), but the statement also returns exact whole-range totals, which remain
O(entries). Snapshot timing is not comparable across runs: the first full snapshot over 500k entries took
1.1-1.5 s, later ones are incremental at 10-17 ms; no snapshot improvement is claimed. Index cost: 37 MB (table incl. all indexes: 206 MB; heap alone 78 MB)
and extra write work per posting (not separately measured).

Statement paging is covered by `tests/test_statement_paging_stage8.py`, which proves the new SQL returns exactly
the same rows and running balances as the old full-window SQL for every page (mutation-checked).

## 3. Online migration under load (zero-downtime check)

`scripts/load_during_event.py`: 6 threads, mixed 40% deposits / 30% balance / 20% wallet statement / 10% hot-account
statement, 60 s, migration 020 (`CREATE INDEX CONCURRENTLY`) applied via `scripts/migrate.py up` at t = 20 s.

| Phase | Requests | Errors | p50 / p95 / p99 / max (ms) |
|---|---:|---:|---|
| before | 496 | 0 | 172 / 738 / 1022 / 1370 |
| during (2.94 s) | 65 | 0 | 99 / 823 / 912 / 912 |
| after | 955 | 0 | 139 / 669 / 819 / 953 |

Result: the index built in 2.94 s with **no failed requests and no latency spike** at this scale and concurrency;
the index is valid. This is evidence for *this* test only (small table, light load, one run). It does not prove
zero downtime for arbitrary migrations or much larger tables, and it is not claimed to.

Two earlier attempts of this experiment were informative failures, kept here on purpose: (a) the runner ignored
the `no-transaction` marker when it sat beyond line 10, so the migration failed with "CREATE INDEX CONCURRENTLY
cannot run inside a transaction block" - the runner now errors on a misplaced marker and a test enforces it; (b)
errors appeared in every phase (the `/dev/shm` defect above), unrelated to the migration.

## 4. Locks, pooling and long transactions
* Lock order is fixed: accounts (sorted ids) then the chain row. Handlers must lock every account they write FK
  rows to (`extra_lock_ids`). Derived tables carry no FK to `financial_accounts` (migration 017).
* Connection pool: SQLAlchemy defaults; connect timeout 10 s (`NOVAPAY_DB_CONNECT_TIMEOUT`); concurrency limiter
  `NOVAPAY_MAX_CONCURRENT_TRANSACTIONS`. Pool size was not tuned or load-tested beyond the 8-worker stress runs.
* Long reads (CSV, whole-range statements) are capped (`CSV_ROW_LIMIT`) so they cannot hold snapshots for long.

## 5. Not measured / open
Multi-instance API behaviour, pool exhaustion limits, WAL archiving/PITR, restore time (see
`docs/backup-recovery.md`), tables beyond 500k entries, cold-export throughput at scale, and any production traffic.

## Phase 1 measurements (2026-12-12, development machine, isolated database)

`scripts/load_100_users.py` starts a real uvicorn server against a disposable database and drives P2P transfers back-to-back from N simulated users (one funded wallet pair each).

| Users | Throughput | p50 | p95 | p99 | Errors |
|---|---|---|---|---|---|
| 1 | 5.5 tx/s | 167 ms | 247 ms | 358 ms | 0 |
| 8 | 13.2 tx/s | 548 ms | 750 ms | 837 ms | 0 |
| 100 | 10.1 tx/s | 6,091 ms | 6,801 ms | 7,108 ms | 0 |

**Speed Demon (p99 < 100 ms at 100 concurrent users): NOT MET.** The cause is structural, not a tuning gap: every posting appends to one hash chain and serialises on the single `ledger_chain_state` row (and each request makes several database round trips with two commits), so throughput is bounded at roughly 10-25 postings/s on this Windows/Docker machine regardless of the number of users; at 100 users the queueing delay dominates. Reaching the target would require a different design (batched chain appends or per-shard chains). Synthetic, single machine, single run: relative evidence, not capacity.

### Cost of partitioning the live ledger (migration 030), measured A/B
Two disposable databases, identical data, same machine: one migrated to 029 (unpartitioned), one to 034 (partitioned).

| Measurement | Unpartitioned | Partitioned |
|---|---|---|
| `post_transaction` deposit, 4,000 postings, mean / median / p95 | 42.9 / 38.0 / 75.8 ms | 42.8 / 37.8 / 75.9 ms |
| P2P through the API executor on 8,000 entries, 150 requests, mean (two runs; machine busy, +-30 % noise) | 98 / 151 ms | 119 / 170 ms |

The core posting path is unchanged. Queries that cannot be pruned by `effective_date` (most application queries filter by account, journal or metadata) now touch every partition, so each extra partition adds planning and scan overhead (about 0.1 ms of planning per partition in `EXPLAIN`). The first full-suite run after the migration exposed one query that became **19x slower** (the closure "outstanding loan" check: 0.26 s -> 4.8 s on a 17,000-entry ledger, because the planner turned a correlated sub-select into a nested loop over every partition); it was rewritten (candidates materialised, account filtered by index; migration 030 also adds `idx_ledger_reference_id` and ANALYZEs the partitioned parent). Two consequences are built in: the migration creates only the months from the earliest entry to 12 months ahead (14 partitions on a new ledger, not 48), and `manage_partitions.py create` extends the set monthly. Other partition-unfriendly queries may exist; `EXPLAIN` any slow report after partitioning a large ledger.
