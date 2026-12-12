# Phase 2 review (Days 6-10, PDF pp.50-53)

> **Update 2026-12-11:** the test and coverage figures quoted below (387 passed, 6 skipped, 96%) are **historical** (the P0 release stage, 2026-12-05). The project has since gained Stages 4-8 (job scheduler, FX report job, crash recovery, request-hash migration 026, Parquet cold export). Current evidence: last verified full Docker suite at `c9f9888` = 780 passed, 8 skipped, 0 failed; freshly measured coverage in `docs/coverage/README.md`. Statements below that the scheduler, Parquet or crash-recovery proof are missing describe the state at the time of writing and are superseded by `docs/reviews/final-review.md` section 5.

Retrospective review written against the repository as it stands. Implemented behaviour, measurements and open gaps are
separated. All figures are from files in this repository; the coverage and test counts come from the Docker run exported to
`docs/coverage/` (387 passed, 6 skipped, 96% line coverage; command in `docs/coverage/README.md`).

## 1. Architecture

```mermaid
flowchart LR
  C[Client] -->|HTTP, X-User-Id or JWT| MW[Auth + audit-log middleware]
  MW --> R[Routes: transactions, accounts, fx, reports, audit, health]
  R --> X[transaction_executor<br/>per-user idempotency]
  X --> H[Handler registry<br/>23 handlers]
  H --> L[ledger_service.post_transaction<br/>balance check, lock, hash]
  L -->|1. accounts ORDER BY id FOR UPDATE| DB[(PostgreSQL 16)]
  L -->|2. ledger_chain_state FOR UPDATE| DB
  L --> E[(ledger_entries<br/>immutable, hash chain)]
  R --> S[Reports, trial balance,<br/>snapshots, audit, anomalies]
  S --> E
  A[archive_service + scripts] -->|verified copies| W[(ledger_entries_archive<br/>monthly partitions)]
  E --> A
```

Request path for a posting: authenticate, open the idempotency bookkeeping session, resolve the handler, lock accounts in
sorted order, lock the chain row, allocate the next `chain_position`, compute the SHA-256 link, insert balanced entries,
commit. Details: `docs/architecture/overview.md`, ADR-002, ADR-005.

## 2. API summary
28 operations on 27 paths (`docs/api/openapi.yaml`): Health 2, Transactions 4, Accounts 4, Reports 10 (trial balance, reconciliation x2,
income statement, balance sheet, account balances, snapshots x4), FX 5 (rates x3, conversion lookup, currency exposure), Audit 2, plus the
root path. Authorization policy per endpoint: `docs/security.md` and `docs/api/endpoint-inventory.md`.

## 3. Day-by-day status

| Day | Objective | Status | Evidence / gap |
|---|---|---|---|
| 6 | exchange_rate_snapshots, validity window, FX type #15, stale rejection | DONE | migration 011, `fx_service.py`, `test_fx.py` (20 tests); incident-006 |
| 6 | seeds for USD/EUR/GBP/JPY to INR | DONE | `seeds/exchange_rates.sql` (4 sample rows labelled `SAMPLE_SEED`) |
| 6 | FX journal pattern | DEVIATION | PDF's 5-line example does not balance; we post an 8-line per-currency-balanced pattern (`submission-notes.md` #6) |
| 7 | Two or more concurrency strategies; 50 concurrent withdrawals = 20 successes; 20 concurrent P2P | DONE | `test_50_concurrent_withdrawals_exactly_20_succeed`, `test_20_concurrent_p2p...`; ADR-002 |
| 7 | `tests/load/` with k6/Locust | MISSING at the time; **closed in Phase 3** | k6 scripts now in `backend/tests/load/` (`docs/performance.md` 3.2); at the time of this review only thread-based pytest tests existed |
| 8 | Full reversal (#16), partial refund (#17), 3 fee policies, over-refund prevention, race test | DONE | `test_refunds.py` (23 tests), `test_reversal_service.py`, `test_refund_service.py`; incident-008 |
| 8 | `reversals` table, Reversal Summary report | MISSING | reversals are REVERSAL journals + unique index |
| 9 | All 20 types, each with >= 3 integration tests; 500 random transactions across all 20 types | PARTIAL | 23 handlers registered; `test_transaction_types.py` has 41 tests for the non-refund types, so an average below 3 per type; the 500/1000 runs use 11 transaction kinds, not all 20, and a weighted (not uniform) mix |
| 10 | Full suite, coverage over 80%, trial balance with 1,000 random transactions | DONE | coverage and counts: `docs/coverage/README.md`; 1000-transaction run in `docs/benchmarks/stress_report_stage8.jsonl` |
| 10 | Coverage export to `docs/coverage/` | DONE | HTML + JSON added in remediation |
| 10 | incident-010 | DONE | added in remediation |
| 10 | "No outstanding incident cards" | PARTIAL | all seven cards now have a post-mortem; gaps recorded in each (rate limiting absent, no test for missing `created_by` *(historical: `test_created_by_p1.py` was added later)*, lifecycle states absent *(historical: see ADR-008)*) |

## 4. Incident response summary

| Card | Design response | Post-mortem | Main residual gap |
|---|---|---|---|
| 2 duplicate P2P | idempotency (ADR-005) | incident-002 | no stale-PROCESSING job (argued unnecessary, not tested *(historical: proven by the Stage 7 real process-kill tests, `docs/crash-recovery-evidence.md`)*) |
| 4 trial balance | reconciliation + hash chain | incident-004 | not scheduled; ledger-vs-snapshots only |
| 6 stale rate | validity windows, `STALE_RATE` | incident-006 | no live feed; admin-ingested rates |
| 8 refund as credit | refund/reversal contra-posting, derived cap | incident-008 | no reversals table or summary report |
| 10 double spend | ordered row locks | incident-010 | chain lock caps throughput |
| 12 missing metadata | NOT NULL + app check | incident-012 | no named test for the rejection |
| 14 downtime migration | online DDL rules | incident-014 | live proof for one migration only |

## 5. Known issues going into Phase 3
Native partitioning of the live ledger is not done (ADR-003, deliberate); *(historical: the opt-in scheduler with EOD, hash-verification and report-only FX jobs was added in Stages 4-6)* revaluation posting not scheduled; no rate limiting; no CI or pre-commit; PDF
transaction-lifecycle states and entry-level status are absent; UUIDs are v4. See `docs/submission-notes.md`.
