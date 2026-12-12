# Submission notes: deliberate errors and design decisions

Running list (the specification states Part A / Part C contain deliberate errors).

| # | Where | Issue | Our handling |
|---|-------|-------|--------------|
| 1 | A4.2 type 4 | "Debit Wallet A / Credit Wallet B" inverts an ASSET wallet | Credit sender, debit recipient (ADR-006) |
| 2 | A5.1 | Fee revenue shown as a debit | Revenue credited via 4-line pattern (ADR-006) |
| 3 | A6.1 | Trial-balance query references `accounts` and `ledger_entries.status`; neither exists in our schema, and raw net_balance ignores account type | Status comes from `journal_transactions`; balances use each account's normal side (Stage 2) |
| 4 | A7.2 | Partitioned DDL uses `account_id UUID` | `financial_accounts.id` is BIGINT (existing FKs) |
| 5 | A9.1 | Partial unique index with `NOW()` | Not valid PostgreSQL; generation rotation (ADR-005) |
| 6 | A3.2 | Five-line FX example does not balance as printed (and omits the customer liability) | Eight-line, per-currency balanced pattern plus a 4003 markup line (Stage 5, `services/transactions/fx.py`); revaluation to 4020 per ADR-007 |

---
*Sections below were added in the final compliance remediation (P0). The table above is unchanged.*

## A. Part A deliberate errors and corrections (consolidated)
The six rows above are the errors found while implementing. Their corrections are implemented, not only documented:
#1 and #2 in `services/transactions/p2p.py` and `common.py` (tests `test_transaction_types.py`, `test_refunds.py`), #3 in
`trial_balance_service.py` (`test_trial_balance.py`), #4 in the BIGINT account ids (migration 001), #5 in ADR-005 and
`transaction_executor.py` (`test_expired_key_creates_new_transaction`), #6 in `services/transactions/fx.py` (`test_fx.py`).
No other Part A errors have been identified. This list is not claimed to be exhaustive.

## B. Part C case-study decisions
Full analysis with an implemented/partial/proposal tag for every answer: `docs/case-studies/part-c-analysis.md`. Decisions:
* Refund race (Case 4): pessimistic row locking rather than SERIALIZABLE (ADR-002); refunded total is derived from immutable
  ledger entries, not a stored counter (`returned_principal`). We have **no** refunds table, unlike the PDF narrative.
* Rounding (Case 2): `Decimal`/`NUMERIC` everywhere; no rounding-difference account exists (proposal only).
* Reconciliation (Cases 1, 3): only ledger-vs-snapshots reconciliation is implemented; NPCI and third-party confirmation
  interfaces are design proposals.
* Anomaly detection (Case 3): 14 checks, one opt-in heuristic (large round amounts); no after-hours or unusual-account heuristics.
* Liquidity (Case 5): measured throughput is about 23 postings/s on the developer machine, far below 10,000/minute; no queueing,
  rate limiting or dashboard exists.
* The narrative facts about Paytm, Revolut, Wirecard, Razorpay and SVB were taken from the PDF and **not independently verified**.
  Case 4 is hypothetical per the PDF. No separate deliberate Part C errors were identified.

## C. Deviations from the specification (consolidated, none hidden)
| # | Specification | What we built | Reason / status |
|---|---|---|---|
| D1 | UUID v7 for all identifiers (p.44 #9; A2) | **Phase 1:** `entry_id`, journal ids and snapshot ids default to UUID **v7** for new rows (migration 027: SQL function `uuid_generate_v7()`; Python `app/utils/uuid7.py` in the ORM). Account ids stay BIGINT. **Historical rows keep their v4 ids** (the ids are part of the hash chain and are never rewritten) | Compliant for new rows; the legacy ids are a deliberate, documented limit. Tests: `test_uuid7_p1.py`. *(Earlier versions of this row said v4 and "Not compliant".)* |
| D2 | Entry-level `status` PENDING/POSTED/REVERSED on `ledger_entries` (A2.3) | No `status` on entries. `journal_transactions.status` is DRAFT/POSTED/REVERSED; entries are only written when a journal posts | Entries are immutable, so a mutable status column would conflict with the triggers; state is derived from the journal. **Deviation.** P1 Step 2 decision (ADR-008): a derived view `ledger_entries_with_status` (not read-only at the PostgreSQL level; see ADR-008) (REVERSED derived from the posted reversal link; original rows and journals never updated) is implemented by migration 021 (P1 Step 2 Stage 2, tests in `test_entry_status_view_p1.py`); there is still no physical column on `ledger_entries`, PENDING is never observable, and full/partial refunds do not mark the original REVERSED. |
| D2b | Transaction lifecycle INITIATED, PROCESSING, FAILED, REJECTED, REVERSAL_PENDING (A4.1) | **Phase 1:** persisted in `transaction_lifecycle_events` (migration 029, append-only, transition CHECK covering all seven states), written by the executor and the reversal handler, exposed by `GET /transactions/{id}/lifecycle`; `reversals` table with `UNIQUE (original, key)`. `failure_class` (migration 022) and `lifecycle_state` remain | Tests: `test_ledger_features_phase1.py`, `test_failure_class_p1.py`. *(Earlier text said "not implemented as persisted states"; ADR-008 still describes the Stage 3 design and carries a Phase 1 update.)* |
| D3 | Native monthly range partitioning of `ledger_entries` by `effective_date` (A7, Day 13) | **Phase 1:** migration 030 converts `ledger_entries` to `PARTITION BY RANGE (effective_date)` with monthly partitions (earliest entry month to +12 months, plus a DEFAULT partition) and a `ledger_chain_guard` table that keeps `chain_position` and `idempotency_key` globally unique; the old table is kept as `ledger_entries_pre_partition`; ADR-009 | **Implemented and tested in isolation** (`test_partitioning_phase1.py`, including a populated throw-away-database rehearsal, hash chain VERIFIED, rollback). **Not applied to the main `novapay` database** (still at migration 020; owner's decision). Posting speed is unchanged; queries that cannot be pruned by date touch every partition (one such query was rewritten). ADR-003's earlier deviation decision is superseded by ADR-009. |
| D4 | Cold storage as Parquet in object storage (A7) | Gzip CSV (default) or optional Parquet (`--format parquet`, zstd, exact decimals, UTC timestamps) with SHA-256 manifest on local disk, verified and restorable | Parquet needs the optional `pyarrow` (Stage 8). **No object store (S3) was added: deviation remains for the storage location only.** |
| D5 | Mandatory repository tree `src/{config,models,services,controllers,middleware,utils,validators,routes}`, `tests/{unit,integration,load}`, `docs/{architecture,api,schema,incident-responses}` (p.45) | `backend/app/{routes,services,models,utils,...}`, flat `backend/tests/`, `migrations/`, `seeds/`, `scripts/`, `docs/` | Layout kept from the foundation commit. Docs folders now exist. **Deviation**; repo name `BED-6C-[Name]-Ledger` not applied. |
| D6 | Migration file names `006_convert_to_partitioned_table.sql`, `007_add_new_column_online.sql` | Different numbering (see `docs/migrations.md`) | Follows from D3. |
| D7 | OpenAPI 3.0 | FastAPI emits 3.1; `openapi.yaml` is a mechanical 3.0.3 conversion; passes `openapi-spec-validator` 0.9.0 (Swagger UI rendering not checked) | `docs/api/openapi-notes.md`. |
| D8 | Load tests with k6/Artillery/Locust in `tests/load/` | Thread-based pytest tests and stdlib scripts | Tool not used. |
| D9 | Idempotency: stale-PROCESSING cleanup job every 5 min; partial unique index on `expires_at` (A9) | **Phase 1:** `ops_jobs.cleanup_stale_processing` runs in the opt-in ops worker (`scripts/ops_worker.py`, compose profile `worker`); the partial index is impossible (`NOW()` is not immutable), a plain unique index plus an `expires_at` index is used | The Stage 7 process-kill tests still show no committed PROCESSING row at any kill point; the job is a safety net. Needs the worker to be running. |
| D10 | CI/CD pipeline, ESLint/Ruff + pre-commit, Conventional Commits (pp.32, 58-59) | **Phase 1:** `.github/workflows/ci.yml`, `.pre-commit-config.yaml` and `.github/CONTRIBUTING.md` are written | **The workflow has never been executed** (no remote; `ruff` could not be installed in the working environment). Earlier commit messages are descriptive, not all Conventional Commits. |
| D11 | Hash column name | `ledger_entries.hash` / `previous_hash` | Cosmetic. |
| D12 | `balance_snapshots` migration `004` | Migration `009` | Numbering differs. |

## D. Not implemented (so no one assumes otherwise)
Items still not delivered or not fully met after Phase 1 (`docs/compliance/phase1-matrix.md`): the **Speed Demon** performance target (p99 < 100 ms at 100 users; measured 7,108 ms at 100 users); **S3 / Athena** cold storage (local gzip CSV / Parquet only); **real external integrations** (the payment gateway, bank-transfer API and FX provider are simulated behind interfaces, with real circuit breakers, retry queue and dead-letter queue around them); **CI execution** (workflow written, never run); a physical entry-level `status` column (a derived view is used, by design under immutability); identity normalisation (ADR-008 Decision 5); k6/Artillery/Locust load tooling. Scheduled jobs, the ops worker and the nightly FX revaluation *posting* job are opt-in and run only when started. Migrations 021-034 are **not applied** to the main `novapay` database.
*(Items that earlier versions of this list named as not implemented are now implemented in Phase 1: HTTP 429 rate limiting, payment-gateway and bank breakers, dead-letter queue, quarantine, read-only mode, Reversal Summary and external reconciliation reports, the LRS/KYC/TCS/FEMA scenario, end-of-day settlement, native partitioning, nightly revaluation posting. The refund-ratio breaker (Part C proposal) remains unimplemented.)*
*(Historical note: earlier versions of this list also named the hot-ledger UPDATE/DELETE trigger test and the missing-`created_by` test; both now exist as `test_ledger_immutability_p1.py` and `test_created_by_p1.py`.)*

## E. AI-tool acknowledgement (required by PDF E5, p.62)
* **Tool:** Claude Code (Anthropic's coding assistant, used as a CLI/VS Code extension) with Claude models.
* **Areas where it assisted:** nearly all of the implementation and its documentation: database migrations, the posting engine,
  transaction handlers, authorization and JWT mode, audit/anomaly/reporting/archival services, scripts, the pytest suite, stress
  tests, performance measurements, the K1/K2 security remediation, the compliance audit, and the P0 documents (incident reports, ADRs,
  reviews, case-study analyses, schema diagram, OpenAPI export).
* **How it was controlled:** work was staged with explicit rules (no database resets, no weakening tests, no invented results, no
  pushing), results were verified by running the test suite and checks, and defects found along the way are listed in
  `docs/performance.md` and `docs/release/final-release-report.md`.
* **Author's declaration (to be completed by the project author):** the PDF requires that the author understands every line and can
  explain it at review. This file cannot make that declaration on the author's behalf. [ ] I have reviewed and can explain the code,
  tests and documents in this repository. Name / date: ____________________

## F. Follow-ups recorded with the P1 Step 1 commit (not yet addressed)
1. **Raw-header versus normalized identity.** `post_transaction` now strips surrounding whitespace from `created_by`
   (Incident Card 12 fix). Everywhere else the actor is the raw `X-User-Id` string: ownership checks compare it
   unstripped with `financial_accounts.owner_reference`, the ledger idempotency key is `"<raw user>:<key>:g<n>"`,
   `idempotency_keys.user_id` stores the raw value, and the request log's `actor` field is the raw header. Consequence: a padded
   id such as `" alice "` is stored on ledger rows as `alice` but is authorised, keyed and logged as `" alice "`. Whitespace-only
   ids are now refused (tested), but the two representations can still differ for padded ids. Proper fix: normalise (strip, then
   validate) once at authentication, before any other use, and add a test that the stored creator, the owner comparison and the log
   agree. In JWT mode the subject comes from the verified token, so only header mode is affected.
2. **Transaction logging statements in earlier P0 documents are inaccurate.** `docs/reviews/phase1-checklist.md` and the earlier
   audit said there are no transaction-level log fields. `transaction_executor._log` does emit a structured `transaction` event
   (journal id, type, status, user, idempotency key, account ids, duration, error); only the per-request `api_request` log lacks
   those fields and takes its actor from the raw header. The documents should be corrected.
3. **Host-timezone sensitivity of older tests.** Tests that use `date.today()` (for example interest accrual) fail on a machine
   whose local date is ahead of UTC (observed between 00:00 and about 05:30 IST); the application validates against UTC. The Docker
   suite runs in UTC and is unaffected. New P1 tests use the UTC date; the older ones were left unchanged.
4. **Unproven by tests.** (Stage 7 now covers a real process kill at executor level; killing the HTTP server process itself is still not exercised.) TRUNCATE behaviour on `ledger_entries` (deliberately not attempted).

## G. P1 Step 2 Stage 1 corrections

* Follow-up F2 (inaccurate logging statements) is corrected in `docs/reviews/phase1-checklist.md` (row 5). No other document in `docs/` (excluding generated coverage HTML) was found to repeat the claim. F1 (identity normalisation) is designed in ADR-008 Decision 5 and is still **not implemented**.
* Decisions recorded in `docs/architecture/ADR-008-transaction-lifecycle-and-entry-status.md`: native partitioning stays a documented deviation (no spike or migration); UUID v7 stays a documented deviation; Parquet is an optional addition with CSV as default (*historical wording; implemented in Stage 8, see below*); FX revaluation scheduling will start report-only.

* Stage 2: migration 021 adds the view `ledger_entries_with_status` (read-only by use; PostgreSQL reports it as auto-updatable and insertable, and UPDATE/DELETE through it are rejected solely by the immutability triggers on `ledger_entries`, see ADR-008) and **no index** (the existing `uq_one_posted_reversal_per_original` already serves the lookup). Historical 4xx `response_status` values will be used only as supporting evidence when Stage 3 backfills `failure_class`; they do not prove the original business outcome.
* Stage 3: migration 022 adds `idempotency_keys.failure_class` and `failure_class_backfilled`. The migration classified the 4,679 existing FAILED rows in `novapay_test` (all REJECTED, because every stored status was 4xx) from `response_status`; this is evidence, not proof of the original outcome, and those rows are flagged `failure_class_backfilled = TRUE`. It has **not** been applied to the main `novapay` database (pending approval). `docs/api/openapi.yaml` declares no schema for the journal response body, so the new `lifecycle_state` field is documented in ADR-008 only.
* Stage 4 (batch 1): transient conflicts (409 `TXN_4091`) and 503s are classed FAILED with `idempotency_keys.failure_retryable = TRUE` (migration 023); business-rule refusals stay REJECTED. HTTP responses and error bodies are unchanged. Migrations 021-023 are applied to `novapay_test` only, **not** to the main `novapay` database.
* Stage 4 (batch 3): migration 024 `job_runs` and `scheduler_service.py` / `scripts/scheduler.py` (opt-in compose profile `scheduler`) provide duplicate-safe claims, retries with backoff and stale-run takeover. No job is registered and nothing posts. Migrations 021-024 are applied to `novapay_test` only.
* Stage 5: `eod_trial_balance` (23:55 UTC) and `hash_chain_verification` (02:00 UTC) are registered, read-only (READ ONLY transaction + advisory lock) and disabled unless named in `NOVAPAY_SCHEDULER_JOBS`. Corruption and imbalance are tested on a throwaway schema only; no repair or rewrite capability exists. Run on `novapay_test` via the CLI: trial balance EUR/INR/USD each balanced; chain VERIFIED (273,152 entries). Not applied to the main `novapay` database.
* Stage 5 (corrections): integrity/validation findings (`TrialBalanceUnbalanced`, `ChainVerificationFailed`) are terminal; they are never retried automatically and need `scripts/scheduler.py retry ... --operator NAME`; infrastructure failures still back off and retry. The compose `scheduler` service passes both schedule variables (empty = default); verified inside the container with defaults, custom and empty values.
* Stage 5 follow-up: operator retries are audited durably. Migration 025 adds the append-only `job_run_events` table (operator, attempt, optional reason, replaced failure, timestamp), written in the same transaction as the takeover; `scripts/scheduler.py history` reads it. The retry classification (everything except the two integrity findings is transient) is documented in ADR-008 with an allow-list proposal that is not implemented. Migration 025 is applied to `novapay_test` only.
* Retry classification is now an explicit allow-list: only `OperationalError`, `InterfaceError`, `ConnectionError`, `TimeoutError` and `JobBusy` retry automatically; every other exception, including unexpected `ValueError`/`TypeError`, is terminal and needs `scripts/scheduler.py retry`. No schema change.
* Stage 6: `fx_revaluation_report` (23:30 UTC, opt-in, `REPORT_ONLY`, READ ONLY transaction) reports per-currency exposure, rate age/status, the unrealised result revaluation would book and any currency it could not value. It posts nothing and does not call the revaluation handler. Missing/stale/expired rates are listed, never substituted; the report is then `complete=false` and the aggregate adjustment is `null`. The difference is reported in aggregate only (the ledger keeps the INR carrying in aggregate on 1050-INR). It is not accounting revaluation. No schema change.
* Stage 7: real operating-system kills of a worker running `process_transaction` at four lifecycle points (after the PROCESSING insert, before the journal commit, after the journal commit, after the bookkeeping commit), plus live/stale/concurrent recovery, against the disposable database `novapay_crash_p1`. Result: no committed PROCESSING row ever exists, so no cleanup job is added; no duplicate posting at any point; the hash chain verifies after every scenario. **Defect found and fixed:** a retry after a kill between the journal commit and the bookkeeping commit was wrongly rejected by one-shot guards (e.g. `BILL_ALREADY_PAID`) although the payment had posted; `_execute` now skips `check_limits` only for the request's own ledger key. Not covered: the HTTP layer. Evidence: `docs/crash-recovery-evidence.md`. No schema change in Stage 7.
* Crash-recovery hardening (migration 026): the Stage 7 fix still rebuilt the request first, lost the request hash with the rolled-back key row, and let a changed retry poison the key. `journal_transactions.request_hash` (write-once, nullable, never backfilled) now identifies the journal by the canonical request hash before any rebuild; adoption is a 200 `Idempotent-Replayed` replay, a different body is a 409 that persists nothing, and legacy NULL-hash journals take a conservative rebuild-and-verify path (limitations in ADR-008 Decision 4). Follow-up after review: the legacy branch persists nothing on any failure (no key poisoning), adoption verifies `created_by` and `transaction_type`, and `X-Idempotency-Key` may not contain `:` (user ids such as `ADMIN:ops` stay valid) so ledger keys are unambiguous.

## H. Final status (2026-12-11; Phase 1 update 2026-12-12 below)
* **Code state:** commit `c9f9888` (Stage 8). The final documentation/submission commit follows it and changes documentation, coverage artefacts and PDFs only (no application code, schema or migration).
* **Stage 7 (crash recovery):** real process-kill tests, hash-first recovery with the request hash persisted on journals (migration 026), owner/type-verified adoption, `:` rejected in client idempotency keys. Evidence: `docs/crash-recovery-evidence.md`.
* **Stage 8 (Parquet):** `export-cold --format parquet` with verify and restore, same content digest as CSV, optional `pyarrow` (installed in the Docker image; CSV remains the default and needs no extra dependency). Local files only (no object store).
* **Scheduler and FX report:** opt-in compose profile `scheduler`; jobs `eod_trial_balance`, `hash_chain_verification` and the report-only `fx_revaluation_report`. FX revaluation *posting* is not scheduled.
* **Migrations:** 35 files: numbered `001`-`034` (34 numbered migrations) plus `001a_create_journal_transactions.sql`. 021-034 are applied to isolated/test databases only; the main `novapay` database is at 020 and is untouched (0 ledger rows). Applying them is the project owner's decision. *(At `c9f9888` there were 27 files, 001-026 plus 001a; the clean-clone run below used those 27.)*
* **Tests:** last verified full Docker suite at `c9f9888`: 780 passed, 8 skipped, 0 failed. Fresh coverage run 2026-12-11: 780 passed, 8 skipped, 0 failed, 97% line coverage of `app/` (3,743 statements, 125 missed); details in `docs/coverage/README.md`. A separate clean-clone run (2026-12-11/12, commit `be35092`, isolated Compose project) gave 780 passed, 0 failed, 8 skipped in 39m 50s, 97% (129 missed), 27 migrations applied, hash chain VERIFIED over 21,440 entries; see the "Clean-clone verification" section of `docs/coverage/README.md`. Earlier counts (351/387 passed, 96%) in older documents are *historical*.
* **Not delivered / limits (honest list):** see section D (updated for Phase 1).
* **Phase 1 (2026-12-12; uncommitted working tree on top of `be35092`, nothing pushed):** Parts A and B work (migrations 027-034, resilience, reports, UUID v7, partitioning, remittance, settlement, closure). Full Docker suite in an isolated database: **886 passed, 0 failed, 8 skipped** (10m30s; the 8 skips are container-only tests that pass on the host); line coverage **95%** of `app/` (5,454 statements, 247 missed); hash chain **VERIFIED over 22,227 entries**; OpenAPI 3.0.3 with 58 paths validated. The tested image was built from the same files as the working tree at that time (file hashes compared); the result is for that working tree, **not for any commit** (HEAD `be35092` was not re-tested with these changes). The CI workflow has not been executed; Speed Demon is not achieved; external integrations are simulated; S3/Athena is unavailable; the main `novapay` database was not migrated. Earlier figures (780 passed, 97%, 27 files) in this document and in `docs/coverage/README.md` are kept as the history of the Stage 8 and clean-clone runs.


## I. Actions that remain with the author
1. Complete the personal AI-acknowledgement declaration in section E (it is deliberately left unchecked here).
2. Confirm or correct the name segment in the submission file names (`493556C_<YourName>_<Deliverable>`) and upload/assemble per specification Part F.
3. A `docker compose up` from a local clean clone was run on 2026-12-11/12 in an isolated Compose project at `be35092` (27 migrations applied, API healthy; see `docs/coverage/README.md`). That clone pre-dates Phase 1; repeat it after the checkpoint commit. Decide when to apply migrations 021-034 to the main database.
4. Transfer the repository as the specification requires (not verifiable from here). The CI workflow still needs a real run on GitHub Actions. The submission PDFs have **not** been regenerated for Phase 1 and still describe the 27-migration / 780-test state; regenerate them before submission.
