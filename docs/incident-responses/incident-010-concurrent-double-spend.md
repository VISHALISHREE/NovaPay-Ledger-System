# Incident 010: concurrent withdrawals drove an account to INR -8,500

**Source:** PDF Part B3 (p.30), Day 7 (pp.50-51), Day 10 (pp.52-53). **Status:** implemented and tested.

## The incident (from the card)
Two concurrent withdrawals on the same account both succeeded and left it at negative INR 8,500 (a real financial loss).
Required response: `SELECT FOR UPDATE` or optimistic locking, and negative-balance prevention.

## Root cause (classic check-then-act / TOCTOU)
Both requests read the balance, both saw sufficient funds, both debited. The check and the write were not serialised.

## Design response (implemented)
Strategy 1, pessimistic row locks: every posting locks all touched `financial_accounts` rows in ascending id order
(`account_service.lock_accounts`: `ORDER BY id ... FOR UPDATE`), then the balance is derived and checked **while the lock
is held**. Fixed ordering prevents deadlock between opposite-direction transfers.
Strategy 2, a single serialisation point for the hash chain: the `ledger_chain_state` row is locked `FOR UPDATE` after the
accounts (`ledger_service.py`), so chain positions are gapless and allocated under the lock (migration 018).
Supplementary: `pg_advisory_xact_lock` for business keys (a bill, a promo code, a chargeback) in
`transactions/common.advisory_lock`; `FOR UPDATE` on the idempotency row and on the original journal for refunds.
Rationale, trade-offs and measured numbers: ADR-002.

## Evidence
* `test_stress_stage8.py::test_50_concurrent_withdrawals_exactly_20_succeed`: 50 concurrent withdrawals of 500 against a
  wallet funded for 20: **20 succeeded, 30 rejected, final balance 0.0000** (1.95 s; `stress_report_stage8.jsonl`).
* `test_api_transactions.py::test_concurrent_withdrawals_cannot_overdraw`, `test_concurrent_p2p_both_directions_no_deadlock`;
  `test_post_transaction.py::test_concurrent_transactions_prevent_double_spending`.
* `test_stress_stage8.py::test_20_concurrent_p2p_to_one_receiver_and_ring_without_deadlock`: 0 deadlocks.
* After each stress scenario a battery asserts no 5xx, chain verified, trial balance balanced and no negative wallets.

## Defects this work exposed (kept for honesty)
Deadlock between snapshot/archive FK checks and posting (migration 017), an unlocked FK write in the reward-points grant
handler (fixed with `extra_lock_ids`), and chain-position gaps from rolled-back postings (migration 018).
See `docs/performance.md` section 1.

## Limitations
* Non-negativity is enforced by application logic under lock, not by a database CHECK (wallet balances are derived, not stored).
* Throughput is bounded by the single chain lock: roughly 20-25 postings per second on the developer machine.
* The PDF's `src/services/concurrencyControl.js` is not provided as such (locking lives in `src/services/ledger_service.py` and `account_service.py`). Concurrency is exercised with threads inside pytest (`tests/load/test_stress_stage8.py`) and with k6 scripts (`tests/load/concurrent-withdrawal.js`, `concurrent-p2p.js`).
