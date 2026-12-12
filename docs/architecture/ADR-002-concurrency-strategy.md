# ADR-002: Concurrency strategy and benchmark results

**Status:** Accepted (written retrospectively; the implementation predates this record). Evidence: the tests and benchmark
files cited below. Numbers come from `docs/benchmarks/stress_report_stage8.jsonl` and `docs/performance.md`; none are new or estimated.

## Context
PDF A4.3 / Day 7 require at least two concurrency-control strategies, prevention of double spend, deadlock freedom, and a
load test (50 concurrent withdrawals on INR 10,000 at INR 500 each: exactly 20 succeed).

## Decision
1. **Pessimistic row locking** on every touched account (`SELECT ... ORDER BY id FOR UPDATE`, ascending ids), then balance
   check, then write, all in one transaction (`account_service.lock_accounts`, `ledger_service.post_transaction`).
2. **A single serialisation point for the global hash chain**: the `ledger_chain_state` row, locked `FOR UPDATE` after the accounts.
   Chain positions are allocated explicitly under that lock (`last_position + 1`, migration 018).
3. **Advisory transaction locks** (`pg_advisory_xact_lock`) for business keys that are not account rows: bill reference,
   promo code, chargeback original (`transactions/common.advisory_lock`).
4. **Unique constraints as the backstop**: `UNIQUE(idempotency_key)`, `UNIQUE(chain_position)`, partial unique index
   `uq_one_posted_reversal_per_original`.
5. **Lock order is fixed**: accounts (sorted) -> chain row. Handlers must lock every account they write FK rows to
   (`extra_lock_ids`). Derived tables carry no FK to `financial_accounts` (migration 017), because FK checks took
   `FOR KEY SHARE` locks that deadlocked with posting.
6. An admission gate limits in-flight requests (`NOVAPAY_MAX_CONCURRENT_TRANSACTIONS`, default 20) so the pool is never exhausted by
   the two connections each request uses (ADR-005).

## Alternatives (post-hoc analysis; none was implemented or benchmarked)
| Option | Verdict |
|---|---|
| `SERIALIZABLE` isolation with retry | **Not implemented.** Would avoid explicit locks but produces serialization failures requiring client/server retry loops; the chain row is a hot spot either way. |
| Optimistic locking with a version column | **Not implemented.** Balances are derived, not stored, so there is no row to version. |
| Per-account chains (no global lock) | Rejected: would lose a single total order for tamper evidence and the global gapless position. |

Only strategies 1-3 are exercised by tests; SERIALIZABLE was not benchmarked, so no comparative numbers exist.

## Benchmark results (developer machine, Windows 11, Docker Desktop, PostgreSQL 16; not production capacity)
| Scenario | Measured result |
|---|---|
| 50 concurrent withdrawals, wallet funded for 20 | 20 succeeded, 30 rejected, final balance 0.0000, 1.95 s |
| 20 concurrent P2P into one wallet / ring | 1.19 s / 0.77 s, 0 deadlocks |
| Refund + reversal race, 32 jobs over 8 payments | 12 succeeded, 20 rejected, 1.21 s |
| 500 mixed random transactions, 8 workers | 487 posted, 13 business-rule 422s, 0 5xx, 21.06 s, 23.7 req/s, p50 205 / p95 967 / p99 1174 ms |
| 1000 mixed random transactions, 8 workers | 990 posted, 10 business-rule 422s, 0 5xx, 43.38 s, 23.1 req/s, p50 205 / p95 911 / p99 1191 ms |

Each scenario was followed by integrity checks (chain verified, trial balance, snapshots, balance sheet, no negative wallets).
Tests: `test_stress_stage8.py`, `test_api_transactions.py` (concurrent cases), `test_refunds.py` (race cases).

## Consequences
* Throughput is capped near 20-25 postings per second here because every posting serialises on one row. Scale reads, not writers.
* The PDF's "Speed Demon" target (p99 under 100 ms at 100 concurrent users) is **not met**: measured p99 was about 1.2 s at 8 workers at Stage 8 and, in the Phase 1 measurement (`scripts/load_100_users.py`, 2026-12-12), 358 ms for 1 user, 837 ms for 8 users and 7,108 ms for 100 users (about 10 postings/s), because every posting serialises on the hash-chain row. The Speed Demon badge is not claimed.
* The mixed workload covers 11 transaction kinds, not all 20 (see `docs/submission-notes.md`).
* The Day 7 deliverables `concurrencyControl.js` and `tests/load/*.test.js` do not exist under those names; equivalents live in the files above.
