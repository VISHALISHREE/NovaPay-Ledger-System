# Final review: retrospective and self-assessment

> **Current status (final completion phase, 2026-12-13): 983 passed, 0 failed, 8 skipped, 95 % coverage on the final code, 37 migration files (001-036 plus 001a); a fresh clone of `a26f29d` reproduced this result in an isolated environment. Earlier (Phase 3, 2026-12-12): 974 passed, 95.21 %, hash chain VERIFIED over 22,455 entries, clean-copy `docker compose` run; see `docs/coverage/README.md` and `docs/compliance/final-matrix.md`.** Figures quoted below for earlier phases (27 / 35 migration files, 780 / 886 tests) are history, kept as written.

> **Phase 1 update (2026-12-12).** Sections below describe the state at `c9f9888` (Stage 8) and are kept as written, except where marked. Since then (uncommitted working tree on top of `be35092`): migrations 027-034 (UUID v7 for new rows, native monthly partitioning tested in isolation and **not applied to the main `novapay` database**, persisted lifecycle and `reversals`, closure, LRS/remittance, settlement, contra accounts), HTTP 429, circuit breakers for simulated gateway/bank/FX, retry queue and dead-letter queue, quarantine, read-only mode, Reversal Summary and external reconciliation reports, extra anomaly heuristics, CI workflow (**written, never executed**). Phase 1 full suite on an isolated database: **886 passed, 0 failed, 8 skipped**, **95%** coverage, hash chain **VERIFIED over 22,227 entries**. The **Speed Demon** target is **not achieved** (p99 7,108 ms at 100 users). S3/Athena is unavailable and external integrations are simulated. Statements below that say partitioning, UUID v7, the Reversal Summary, reconciliation, rate limiting, graceful degradation or CI were missing are historical; `docs/compliance/phase1-matrix.md` is current.

Originally written at the end of the P0 documentation remediation and **updated 2026-12-11 for the final submission (code at commit `c9f9888`, Stages 1-8 complete)**. It is a candid assessment, not a score claim: no rubric points are
asserted. Where text below describes the earlier state it is marked *historical*. Test and coverage figures are in `docs/coverage/README.md`; compliance gaps are in `docs/submission-notes.md` (sections C and D).

## 1. What went well
* **Ledger invariants are enforced by the database, not only by code:** immutability triggers, `NUMERIC(19,4)`, unique idempotency and
  chain-position constraints, a partial unique index against double reversal.
* **Evidence over assertion:** stress runs of 500 and 1,000 mixed transactions (0 5xx), each followed by an integrity battery; the 50-withdrawal
  race gives exactly 20 successes. Raw output is kept in `docs/benchmarks/`.
* **Defects were found by testing and fixed forward:** deadlocks (migration 017), chain-position gaps (018), schema drift (019), a silent
  migration-runner bug, and Docker shared-memory 500s. Applied migrations were never edited except one disclosed checksum correction
  (019, before it was ever committed or applied to the main database).
* **Security remediation:** nine read endpoints were found to be under-authorised and fixed (K1); a development password found in git history was
  rotated and purged (K2) with backup first (`docs/release/`).
* **Honest documentation:** known limits are written next to the features they affect (`docs/performance.md`, `docs/security.md`, ADR-003, ADR-005).

## 2. What was challenging
* **A global hash chain versus concurrency.** One total order means every posting serialises on one row (about 23 postings/s measured). The
  design buys tamper evidence at the cost of write throughput.
* **Partitioning versus global uniqueness (resolved in Phase 1 by migration 030 and a `ledger_chain_guard` table; ADR-009).** PostgreSQL's partition-key rule would have removed the uniqueness guarantees the chain depends
  on, so the PDF's native partitioning requirement was not met at Stage 8 (ADR-003; superseded by ADR-009 and migration 030 in Phase 1).
* **Specification errors.** Several PDF examples were wrong or unbalanced (submission-notes table); each needed an accounting decision (ADR-006, ADR-007).
* **Environment friction.** Windows, Docker and IPv6 `localhost` hangs, a host pip SSL problem (coverage only measurable in Docker), and
  Docker's 64 MB `/dev/shm`.
* **Process drift.** Early stages optimised for working features; several PDF deliverables (ADR-001/002/004, incident post-mortems, OpenAPI file,
  coverage export, reviews, Part C analysis) were only written during this remediation, after a compliance audit exposed them as missing.

## 3. What I would do differently
1. Start from the PDF's deliverable list and keep a living checklist from Day 1 instead of auditing at the end.
2. Decide the partitioning question before building the hash chain, e.g. a per-partition chain or a design in which uniqueness is enforced elsewhere.
3. Write a test for every constraint claimed in documentation (*historical:* the hot-ledger UPDATE/DELETE trigger and the `created_by` rejection had no test at the P0 stage; both are now covered by `test_ledger_immutability_p1.py` and `test_created_by_p1.py`).
4. Add CI, a linter and pre-commit hooks and use Conventional Commits from the first commit.
5. Make every PDF scenario an explicit in-scope/out-of-scope decision (settlement run, LRS/TCS, lifecycle states, scheduler) at the start.
6. Use all 20 transaction types in the randomised stress test with a uniform mix, and assert an exact trial balance rather than loose counts.

## 4. Self-assessment against the PDF scoring dimensions (p.32)
| Dimension | Honest status |
|---|---|
| Schema design | Strong constraints and indexes, documented (`docs/schema/`); *(Stage 8: not partitioned, UUID v4; Phase 1: native partitioning in migration 030 tested in isolation, not applied to `novapay`; UUID v7 for new rows)*; no entry-level status column (derived view) |
| Accounting correctness | Balanced per-currency journals, trial balance and balance sheet verified after stress runs; wallets modelled as ASSET (ADR-006); 20 types plus 3 internal handlers, but fewer than 3 tests per type on average |
| Immutability | Triggers + hash chain + tamper tests on copies; hot-table UPDATE/DELETE now directly tested (`test_ledger_immutability_p1.py`); write-once `request_hash` trigger (026) |
| Multi-currency | Snapshots, staleness rejection, Decimal arithmetic, revaluation handler, report-only nightly FX exposure job (opt-in); revaluation posting is not scheduled; no per-currency minor units, no LRS/TCS |
| Concurrency and safety | 50-withdrawal and 20-P2P tests, no deadlocks observed; throughput limited by design |
| Reversal and refund | Full and partial, three fee policies, derived cap, race tests; no separate reversals table/report |
| Reporting suite | Trial balance, P&L, balance sheet, statements, CSV, currency exposure, snapshots; no settlement or external reconciliation reports |
| Code quality and tests | Coverage and counts in `docs/coverage/README.md` (Phase 3, clean copy: 974 passed, 95.21 %); real process-kill crash-recovery tests; k6 load tests; ruff clean; the CI workflow's steps were executed locally but the workflow itself has **never run on GitHub Actions**; 16 of the first 34 commits are non-Conventional (history preserved) |
| Documentation | README (overview, architecture, workflow, concurrency model, API overview, Docker, migrations, testing, limitations), 10 ADRs, 9 incident documents, API/OpenAPI (69 paths, Swagger UI render checked), schema diagram generated from all 37 migrations (PNG), reviews, Part C analysis, crash-recovery evidence, consolidated submission PDFs; some documents are retrospective |
| Incident response | All 7 cards have design responses and post-mortems; residual gaps listed in each |

## 5. What changed after this review was first written
* **Stage 4-5:** `failure_class`/`failure_retryable` (migrations 022-023), the derived entry-status view (021), `job_runs` and the opt-in scheduler with EOD trial balance and nightly hash-chain verification jobs (024), operator-retry audit trail (025).
* **Stage 6:** report-only FX exposure / unrealised-result job (`fx_revaluation_report`, 23:30 UTC). Accounting revaluation posting is deliberately **not** scheduled.
* **Stage 7:** real process-kill crash-recovery tests at four lifecycle points (`docs/crash-recovery-evidence.md`), a fix for retries rejected by one-shot guards after a post-commit crash, the canonical request hash persisted on journals (026) with hash-first recovery, and two defects found in review and fixed (legacy NULL-hash recovery no longer poisons the idempotency key; adoption verifies owner and transaction type; `:` rejected in client keys).
* **Stage 8:** optional Parquet cold export / verify / restore alongside CSV (same content digest; optional `pyarrow`; local files, no object store).
* Last verified full Docker suite at `c9f9888`: **780 passed, 8 skipped, 0 failed**; hash chain verified (507,300 entries in the test database, 0 failed). Fresh coverage run on 2026-12-11 (started 09:57Z): 780 passed, 8 skipped, 0 failed, **97% line coverage** (3,743 statements, 125 missed) - `docs/coverage/README.md`.

## 6. Verdict (final completion phase, 2026-12-13)
The ledger core is implemented, tested and crash-recovery hardened, and the specification's Parts A, B and C functionality is
implemented and tested (full Docker suite on the final code: 983 passed, 8 skipped, 0 failed, 95 % coverage; hash chain verified; per-currency trial
balance balanced; a fresh clone of `a26f29d` reproduced this result in an isolated environment). The project is **still not** a literal match for every line of the PDF. Remaining gaps, all documented and
none hidden (details in `docs/submission-notes.md` and `docs/compliance/final-matrix.md`):
* `src/controllers/` does not exist as a separate package (PARTIAL): route handlers stay in `src/routes/`.
* No S3/Athena object store (local gzip CSV or Parquet); real payment gateway, bank and FX providers are simulated behind interfaces.
* Speed Demon target (p99 < 100 ms at 100 users) not met; 10,000 transactions/minute not achieved (about 23 postings/s measured).
* Day 13 literal archive-then-drop acceptance is only partial (detach refused for partitions younger than 7 years; archive never deletes hot rows).
* No physical entry-level `status` column (a derived view is used under immutability); identity normalisation (ADR-008 decision 5) open.
* Day 13 literal acceptance: live ledger partitions are never detached (it would break hash-chain verification, historical trial balances and immutability); this is a deliberate design decision, not an oversight.
* Code is checked by Ruff (defect rules) but is not auto-formatted by Black or `ruff format`.
* The CI workflow has never run on GitHub Actions; branch protection and daily GitHub commit history cannot be created retroactively.
* The live `novapay` database is still at migration 020; migrations 021-036 are verified on isolated databases only.
* Final clean-clone limitations: the host-side `pip install` failed on a certificate error (PARTIAL; the Docker image installed the pinned dependencies and `pip check` was clean), host-side tests were not run, 8 container-dependent tests are skipped, and the hash-chain/trial-balance scripts ran on the scratch stress database rather than the API stack's empty database.
* The AI-tool acknowledgement in `docs/submission-notes.md` is unsigned; the project owner must sign it.
