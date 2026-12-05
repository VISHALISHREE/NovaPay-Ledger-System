# Incident 008: merchant refund booked as a new credit (revenue double-counted)

**Source:** PDF Part B3 (p.30), Day 8 (p.51). **Status:** implemented and tested.

## The incident (from the card)
A merchant-payment refund was processed as a new credit rather than a reversal; P&L was overstated and the auditor
flagged it. Required response: reversal entries must reference the original, and refunds must be separate from credits.

## Design response (implemented)
* A refund is its own transaction type (#17) whose journal **references the original journal** and contra-posts the
  original revenue/tax lines (`transactions/refunds.py`, `common.original_payment`, `uncharge_lines`); it never uses the
  deposit/credit handlers. Full reversal is type #16 (`reversal_service.py`) with mirror entries. Neither mutates the
  original (immutability triggers).
* Cap: total refunded for an original is **derived from the immutable ledger** (never a mutable counter) and may not exceed
  the original amount; chargebacks share the same cap.
* Three fee policies for partial refunds: `PROPORTIONAL` (default), `FULL`, `NONE`, selectable per request or via
  `NOVAPAY_REFUND_FEE_POLICY`.
* Concurrency: the original journal row is locked `FOR UPDATE`; a partial unique index
  `uq_one_posted_reversal_per_original` (migration 006) blocks a second reversal at the database level.

## Evidence
* `test_refunds.py`: `test_partial_refund_fee_policies[PROPORTIONAL|FULL|NONE]`, `test_refund_is_a_corrective_journal_not_a_credit`,
  `test_total_refunds_never_exceed_original`, `test_full_refund_mirrors_payment_and_fee`, `test_chargeback_and_refund_share_one_cap`,
  `test_reversal_refused_after_refund_and_vice_versa`, `test_reversed_refund_reopens_the_refundable_amount`.
* Races: `test_concurrent_double_refund_results_in_exactly_one`, `test_concurrent_partial_refunds_never_exceed_original`,
  `test_concurrent_refund_and_reversal_cannot_both_win`, `test_concurrent_reversal_requests_allow_only_one`.
* Stress: 32 refund/reversal jobs over 8 payments gave 12 successes and 20 rejections, no double return
  (`docs/benchmarks/stress_report_stage8.jsonl`, scenario `refund_reversal_race`).
* Anomaly checks `REVERSAL_ORIGINAL_MISSING`, `MULTIPLE_POSTED_REVERSALS`, `REVERSAL_AMOUNT_MISMATCH` (`anomaly_service.py`).

## Limitations
* The PDF's separate `reversals` table with `UNIQUE(original_transaction_id, reversal_idempotency_key)` and a "Reversal
  Summary" report are not implemented; reversals are journals of type REVERSAL plus the partial unique index.
* There is no refund-to-transaction ratio circuit breaker (Case Study 4).
