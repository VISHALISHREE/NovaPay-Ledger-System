# P1 Step 2 compliance tracker

Scope: the five Step 2 areas only. A row is "Done" only when the evidence column names a test that ran and passed in the
Docker suite. The earlier full-requirement audit is not reproduced here. Source of truth for design: ADR-008.

| # | Requirement (PDF) | Status | Evidence / note |
|---|---|---|---|
| 1 | A4.1 lifecycle states persisted where meaningful | Partly done | PROCESSING/POSTED/FAILED/REJECTED/REVERSED covered (ADR-008 table). INITIATED has no persisted state; REVERSAL_PENDING declared not applicable. `test_failure_class_p1.py` |
| 2 | A4.1 FAILED vs REJECTED | Done (new keys) | `failure_class` + `failure_retryable`; business-rule refusals REJECTED, transient 409/503 FAILED+retryable. Historical rows classified from stored status/code = evidence only (`failure_class_backfilled`). Not exposed by an endpoint |
| 3 | A2.3 entry-level status | Deviation (derived) | View `ledger_entries_with_status` (POSTED/REVERSED; PENDING never produced). No physical column. `test_entry_status_view_p1.py` |
| 4 | Additive lifecycle API field | Done | `lifecycle_state` on journal responses; OpenAPI schemas added |
| 5 | A9 stale PROCESSING cleanup | Open | Not added. Stage 7 must show whether a committed stale PROCESSING row can exist |
| 6 | A9 process-kill / expiry tests | Open | Simulated interruptions exist (`test_idempotency_p1.py`); real process kill not done |
| 7 | A6.1 scheduled EOD trial balance | Open | Foundation only (Stage 4); job arrives in Stage 5 |
| 8 | A3 nightly FX revaluation | Open | Foundation only; report-only job arrives in Stage 6; **no unattended posting** |
| 9 | Scheduler duplicate protection, retries, recovery | Done (framework) | `job_runs` + `scheduler_service.py`; `test_scheduler_p1.py` (concurrent claim, backoff, max attempts, stale takeover, lost claim) |
| 10 | A7.2 native partitioning of `ledger_entries` | Deviation (documented) | ADR-003 / D3. Not implemented by decision |
| 11 | A7 Parquet cold export | Open | Optional `pyarrow` export planned (Stage 8) |
| 12 | UUID v7 | Deviation (documented) | D1 |
| 13 | Identity normalised at the authentication boundary | Open | Designed (ADR-008 Decision 5), not implemented |
| 14 | OpenAPI journal/error schemas | Done | `openapi.yaml` validated 3.0.3; hand-added, see `openapi-notes.md` |

Databases: migrations 021-024 are applied to `novapay_test` only. The main `novapay` database has not received them.
