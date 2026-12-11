# P1 Step 2 compliance tracker

**Status as of 2026-12-11, code at commit `c9f9888` (Stage 8) plus the final documentation commit:** every row below reflects the implementation at that commit. Last verified full Docker suite at `c9f9888`: 780 passed, 8 skipped, 0 failed ; the fresh coverage run (2026-12-11) reproduced it: 780 passed, 8 skipped, 0 failed, line coverage 97% (`docs/coverage/README.md`).

Scope: the five Step 2 areas only. A row is "Done" only when the evidence column names a test that ran and passed in the
Docker suite. The earlier full-requirement audit is not reproduced here. Source of truth for design: ADR-008.

| # | Requirement (PDF) | Status | Evidence / note |
|---|---|---|---|
| 1 | A4.1 lifecycle states persisted where meaningful | Partly done | PROCESSING/POSTED/FAILED/REJECTED/REVERSED covered (ADR-008 table). INITIATED has no persisted state; REVERSAL_PENDING declared not applicable. `test_failure_class_p1.py` |
| 2 | A4.1 FAILED vs REJECTED | Done (new keys) | `failure_class` + `failure_retryable`; business-rule refusals REJECTED, transient 409/503 FAILED+retryable. Historical rows classified from stored status/code = evidence only (`failure_class_backfilled`). Not exposed by an endpoint |
| 3 | A2.3 entry-level status | Deviation (derived) | View `ledger_entries_with_status` (POSTED/REVERSED; PENDING never produced). No physical column. `test_entry_status_view_p1.py` |
| 4 | Additive lifecycle API field | Done | `lifecycle_state` on journal responses; OpenAPI schemas added |
| 5 | A9 stale PROCESSING cleanup | Done (job not needed, evidenced) | Real kills at 4 lifecycle points never leave a committed PROCESSING row; `stale_processing_keys()` + retry recovers legacy rows; ADR-008 Decision 4, `docs/crash-recovery-evidence.md` |
| 6 | A9 process-kill / expiry tests | Done (executor level) | `test_crash_recovery_p1.py`: real OS kill of a worker process at 4 points, live/stale/concurrent recovery, 24 h boundary; also fixed a retry defect for one-shot guards. HTTP layer (uvicorn) not killed. Hardened by migration 026: the request hash is persisted on the journal and recovery is hash-first (`test_request_hash_recovery_p1.py`, ADR-008 Decision 4) |
| 7 | A6.1 scheduled EOD trial balance | Done (opt-in, not enabled by default) | `eod_trial_balance` job: per-currency, read-only, fails if any currency is unbalanced. `test_scheduled_jobs_p1.py` (balanced, unbalanced scratch, multi-currency, empty ledger, duplicate, concurrent, retry/recovery, no backfill, read-only). No alert channel beyond `system_checks`/logs. An unbalanced result is terminal (no automatic retry; operator `retry` required) |
| 7b | Nightly hash-chain verification | Done (opt-in, not enabled by default) | `hash_chain_verification` job on the existing verifier; corruption detected on scratch data only (hash replaced, amount altered, link broken, entry missing, chain head mismatch); overlap prevented by an advisory lock; a finding is terminal (no automatic retry, operator `retry` required, details preserved), infrastructure failures retry with backoff. Real run on `novapay_test`: VERIFIED, 273,152 entries |
| 8 | A3 nightly FX revaluation | Partial: report-only job done; posting not scheduled | `fx_revaluation_report` (23:30 UTC, opt-in, READ ONLY) reports exposure, rate health and the unrealised result revaluation would book; `test_fx_report_job_p1.py`. **Accounting revaluation is not scheduled and needs separate explicit approval** |
| 9 | Scheduler duplicate protection, retries, recovery, operator-retry audit | Done (framework) | `job_runs` + `scheduler_service.py`; `test_scheduler_p1.py` (concurrent claim, backoff, max attempts, stale takeover, lost claim); `job_run_events` (migration 025) + `test_operator_retry_audit_p1.py` (reason, operator, attempt, failed-retry record, append-only) |
| 10 | A7.2 native partitioning of `ledger_entries` | Deviation (documented) | ADR-003 / D3. Not implemented by decision |
| 11 | A7 Parquet cold export | Done (local files; no object store) | `export-cold --format parquet`, same digest/verify/restore as CSV; optional `pyarrow`; `test_archival_parquet_p1.py`; `docs/archival.md` |
| 12 | UUID v7 | Deviation (documented) | D1 |
| 13 | Identity normalised at the authentication boundary | Open | Designed (ADR-008 Decision 5), not implemented |
| 14 | OpenAPI journal/error schemas | Done | `openapi.yaml` validated 3.0.3; hand-added, see `openapi-notes.md` |

Databases: migrations 021-026 are applied to `novapay_test` only. The main `novapay` database is still at migration 020 (0 `ledger_entries` rows, 0 `archive_cold_exports`) and has not received them; applying them is a deliberate owner action (`docs/migrations.md`).

Still open / not implemented outside this tracker's five areas (see `docs/submission-notes.md` section C/D and `docs/reviews/final-review.md`): A6.3 Reversal Summary report, external reconciliation, A10.1 rate limiting (gateway responsibility), A10.5 graceful-degradation set (cached FX rate fallback, dead-letter queue, quarantine, read-only mode), anomaly heuristics other than large-round-amount, UUID v7, native partitioning of the hot ledger, S3 object store.
