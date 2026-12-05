# Final review: retrospective and self-assessment

Written at the end of the P0 documentation remediation. It is a candid assessment, not a score claim: no rubric points are
asserted. Test and coverage figures are in `docs/coverage/README.md`; compliance gaps are in `docs/submission-notes.md` (sections C and D).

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
* **Partitioning versus global uniqueness.** PostgreSQL's partition-key rule would have removed the uniqueness guarantees the chain depends
  on, so the PDF's native partitioning requirement was not met (ADR-003).
* **Specification errors.** Several PDF examples were wrong or unbalanced (submission-notes table); each needed an accounting decision (ADR-006, ADR-007).
* **Environment friction.** Windows, Docker and IPv6 `localhost` hangs, a host pip SSL problem (coverage only measurable in Docker), and
  Docker's 64 MB `/dev/shm`.
* **Process drift.** Early stages optimised for working features; several PDF deliverables (ADR-001/002/004, incident post-mortems, OpenAPI file,
  coverage export, reviews, Part C analysis) were only written during this remediation, after a compliance audit exposed them as missing.

## 3. What I would do differently
1. Start from the PDF's deliverable list and keep a living checklist from Day 1 instead of auditing at the end.
2. Decide the partitioning question before building the hash chain, e.g. a per-partition chain or a design in which uniqueness is enforced elsewhere.
3. Write a test for every constraint claimed in documentation (the hot-ledger UPDATE/DELETE trigger and the `created_by` rejection have none today).
4. Add CI, a linter and pre-commit hooks and use Conventional Commits from the first commit.
5. Make every PDF scenario an explicit in-scope/out-of-scope decision (settlement run, LRS/TCS, lifecycle states, scheduler) at the start.
6. Use all 20 transaction types in the randomised stress test with a uniform mix, and assert an exact trial balance rather than loose counts.

## 4. Self-assessment against the PDF scoring dimensions (p.32)
| Dimension | Honest status |
|---|---|
| Schema design | Strong constraints and indexes, documented (`docs/schema/`); not partitioned; UUID v4; no entry-level status |
| Accounting correctness | Balanced per-currency journals, trial balance and balance sheet verified after stress runs; wallets modelled as ASSET (ADR-006); 20 types plus 3 internal handlers, but fewer than 3 tests per type on average |
| Immutability | Triggers + hash chain + tamper tests on copies; hot-table UPDATE/DELETE not directly tested |
| Multi-currency | Snapshots, staleness rejection, Decimal arithmetic, revaluation handler; no scheduler, no per-currency minor units, no LRS/TCS |
| Concurrency and safety | 50-withdrawal and 20-P2P tests, no deadlocks observed; throughput limited by design |
| Reversal and refund | Full and partial, three fee policies, derived cap, race tests; no separate reversals table/report |
| Reporting suite | Trial balance, P&L, balance sheet, statements, CSV, currency exposure, snapshots; no settlement or external reconciliation reports |
| Code quality and tests | Coverage and counts in `docs/coverage/README.md`; no CI or lint; non-Conventional commit history |
| Documentation | README, 7 ADRs, 9 incident documents, API/OpenAPI, schema diagram, reviews, Part C analysis (this remediation); some documents are retrospective |
| Incident response | All 7 cards have design responses and post-mortems; residual gaps listed in each |

## 5. Verdict
The ledger core is implemented and tested. The project is **not** a full match for the PDF: see the deviations (native partitioning, Parquet, UUID v7,
entry status, lifecycle states, repository layout) and the not-implemented list. P1 and P2 of the remediation plan address the remaining code and process gaps.
