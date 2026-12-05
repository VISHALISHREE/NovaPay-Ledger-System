# Incident 004: trial balance discrepancy of INR 2,47,000

**Source:** PDF Part B3 (p.30), Day 4 (pp.48-49). **Status:** detection implemented and tested; scheduling is not.

## The incident (from the card)
The trial balance showed an INR 2,47,000 discrepancy; Finance could not close the monthly books; regulatory filing
was delayed (RBI notice risk). Required response: hash-chain verification and automated trial-balance reconciliation.

## Root cause (as far as the card shows)
No automated check compared the books to an independent control, so a discrepancy surfaced only at month-end.

## Design response (implemented)
1. **Prevent:** every journal is validated `SUM(debits) = SUM(credits)` per currency before commit, in one database
   transaction (`ledger_service.py`; `test_unbalanced_transaction_rejected`, `test_failed_posting_leaves_no_snapshot_trace`).
2. **Corrected trial-balance query:** the PDF's A6.1 query is wrong (see `docs/submission-notes.md` #3); ours derives
   balances per currency from `ledger_entries` with account-type sign handling (`trial_balance_service.py`).
3. **Independent control:** the ledger trial balance is compared with the incrementally maintained
   `balance_snapshots` table (migration 009). `GET /api/v1/trial-balance/reconciliation` is read-only;
   `POST /api/v1/trial-balance/reconciliation/runs` records the outcome in `system_checks` (migration 016), which the
   health endpoint reports as the last verification timestamp.
4. **Tamper evidence:** `GET /api/v1/audit/verify` and `scripts/verify_hashes.py` walk the SHA-256 chain and report the
   first broken position (ADR/`docs/architecture/audit.md`).

## Evidence
* `test_trial_balance.py`: `test_trial_balance_endpoint_shape_and_balance`, `test_snapshot_and_ledger_trial_balance_agree`,
  `test_reconciliation_detects_a_corrupted_snapshot`, `test_trial_balance_after_150_random_transactions` (PDF asks for 100+).
* `test_audit_stage6.py`: tamper tests (`test_modified_amount_detected`, `test_missing_entry_detected`, ...).
* Release report: on `novapay_test` (79,050 entries at the time) chain VERIFIED, trial balance and balance sheet balanced,
  152/152 snapshots consistent (`docs/release/final-release-report.md`).

## Limitations
* "Detect within minutes of end-of-day cut-off" needs a scheduler. The repository exposes the endpoints but does **not**
  schedule them (`docs/deployment.md`, "Scheduled jobs"). Operators must run them from cron or a platform scheduler.
* Reconciliation compares the ledger with its own derived snapshots. It does **not** reconcile against external
  systems (bank statements, NPCI files).
