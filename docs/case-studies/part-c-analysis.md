# Part C: case study analyses (PDF pp.37-42)

Every answer is tagged so implemented behaviour is never confused with design intent:

* **[IMPLEMENTED]** exists in the repository; a file and/or test is cited.
* **[PARTIAL]** a smaller form exists; the gap is stated.
* **[PROPOSAL]** a design argument only. **Nothing tagged PROPOSAL is built or tested.**

Facts about the real companies come from the PDF's case descriptions; they were not independently researched.

---
## Case Study 1: Paytm Payments Bank reconciliation (p.37)

### 1.1 Schema choices to prevent reconciliation delays at 10 million transactions/day
Ten million per day is about 116 postings per second on average and several times that at peak.
* **Partitioning [PARTIAL]:** the PDF's answer is range partitioning by date. Our hot ledger is *not* partitioned (ADR-003: PostgreSQL
  requires partition keys in unique constraints, which would drop the global uniqueness of `chain_position` and `idempotency_key`).
  Implemented instead: a monthly-partitioned warm archive (`ledger_entries_archive`, migrations 013-014) and a cold CSV export.
  At 10 M/day a single global hash-chain row would be the bottleneck (we measured about 23 postings/s, `docs/performance.md`), so a
  **[PROPOSAL]** would be one chain per partition/shard plus a periodic root hash over shard heads, which restores partitioned
  unique keys.
* **Indexing [IMPLEMENTED]:** covering index `(account_id, effective_date, chain_position) INCLUDE (entry_type, amount, journal_id)`
  (migration 020). Measured on 500,000 synthetic entries: trial balance 9.9 ms before and 3.8 ms after the query rewrite; hot-account
  statement page 314.9 ms to 140.8 ms (`docs/performance.md` section 2). These are synthetic single-machine numbers.
* **Batch processing [PARTIAL]:** derived `balance_snapshots` are maintained incrementally so a trial balance need not scan the
  ledger; snapshot sets give point-in-time totals. Settlement batching (PDF Scenario 1) is **not** implemented.

### 1.2 Detecting trial-balance discrepancies within minutes of end of day
* **[IMPLEMENTED]** `GET /api/v1/trial-balance/reconciliation` compares the ledger trial balance with the snapshots; `POST .../runs`
  records the result in `system_checks`; `/api/v1/health` shows the last verification. `scripts/verify_hashes.py` verifies the chain.
* **[PROPOSAL]** run the POST from a scheduler a few minutes after cut-off and alert on non-OK. The repository does **not** schedule it.

### 1.3 Journal-entry standardisation across teams
* **[IMPLEMENTED]** one registry of handlers (`transactions/base.py`: `TransactionHandler.build/finalize`; `REGISTRY`), one posting
  function that every handler must go through (`ledger_service.post_transaction`) which enforces balanced debits/credits per currency,
  account/currency validity, idempotency and the hash chain. Line construction helpers (`transactions/common.py`) fix the account
  patterns, so a product team cannot invent its own entry shape without adding a handler. `GET /api/v1/transaction-types` lists them.
* **Limit:** a product team could still add a handler with an unusual pattern; there is no machine-readable pattern catalogue test.

### 1.4 Reconciliation engine against NPCI UPI settlement files
**[PROPOSAL, not implemented].** Match in passes: (1) exact key: NPCI RRN/UTR (stored in `metadata`) + amount + currency;
(2) same amount within the settlement date window, one-to-one by timestamp proximity; (3) many-to-one grouping for batched
credits; remaining items go to an exceptions queue with ageing. Output unmatched-ledger and unmatched-file lists; never edit
the ledger, post a corrective journal instead. The existing reconciliation (ledger vs snapshots only) does not do this.

---
## Case Study 2: Revolut multi-currency rounding (p.38)

### 2.1 Floating point failing for JPY to KWD
Reproduced with CPython 3.12 on this machine, **illustrative rate 0.002029 KWD per JPY (not a market quote)**:

| Test | float (IEEE 754) | Decimal |
|---|---|---|
| `0.1 + 0.2` | `0.30000000000000004` (`== 0.3` is False) | `0.3` (`== 0.3` is True) |
| JPY 1,234,567 x 0.002029 | `2504.936443` | `2504.936443` (single conversion looks identical) |
| Sum of 1,000,000 conversions of JPY 7 each | `14203.000000210075` | `14203.000000` |
| Accumulated difference | | `2.10075E-7` KWD |

A single conversion hides the error; accumulation exposes it. Revolut's reported error was far larger because of scale and mixed
magnitudes. The **expected vs actual** here is the last row. Rounding to a currency's minor unit also leaves a residue:
JPY 7 = KWD 0.014203 exactly, 0.014 after rounding to 3 decimals, residue 0.000203.

### 2.2 Arithmetic module [IMPLEMENTED]
All money is `decimal.Decimal` in Python and `NUMERIC(19,4)` in PostgreSQL; floats are rejected at the API (`test_rate_rejects_float_and_same_currency`,
`test_reports_return_strings_with_four_decimals_never_floats`). Rates are `NUMERIC` with 8 decimals and the inverse is stored explicitly
(`fx_service.py`, `ROUND_HALF_EVEN`). Money is quantised at defined points only. The hash is scale-independent
(`test_decimal_scale_does_not_change_hash`). Limitation: per-currency minor units (JPY 0, KWD 3) are not modelled; every amount is stored at 4 decimals.

### 2.3 Detecting FX holding discrepancies [PARTIAL]
Implemented: balances are checked per currency (the trial balance balances within each currency; the stress battery asserts the
ADR-006 invariant that the liability account equals customer wallets per currency); `GET /api/v1/reports/currency-exposure`.
**Alert threshold: not implemented.** **[PROPOSAL]** alert when the absolute per-currency FX holding drift is non-zero for any
closed day (the invariant should be exact because everything is `Decimal`), and warn above one minor unit.

### 2.4 Rounding reconciliation entry [PROPOSAL, not implemented]
There is no rounding account in the chart of accounts (a search of seeds, migrations and code found none). Proposal: a dedicated
`ROUNDING_DIFFERENCE` account; at end of day compute, per FX conversion, the exact product minus the booked amounts, sum per currency, and
post one balanced journal moving the net sub-unit residue into that account. Auditors can then see the residue explicitly.

---
## Case Study 3: Wirecard audit-trail failure (p.39)

### 3.1 How hash chaining prevents backdating [IMPLEMENTED]
Each entry's SHA-256 covers its content and the previous entry's hash; `chain_position` is gapless and unique and the chain head is
kept in `ledger_chain_state`. Changing or inserting an old entry changes every later hash and breaks `GET /api/v1/audit/verify` at the exact
position. UPDATE/DELETE are blocked by triggers (migration 003). Tests: `test_audit_stage6.py` (`test_modified_amount_detected`,
`test_missing_entry_detected`, `test_incorrect_chain_position_detected`, `test_date_filtered_slice_detects_tampering_at_boundary`).
Limit: a database owner who can disable triggers **and** rewrite all hashes could forge a consistent chain; the head hash should be
anchored externally (see 3.4). Since P1, `test_ledger_immutability_p1.py` executes an UPDATE and a DELETE against the hot `ledger_entries` table and asserts both are rejected with the row unchanged (TRUNCATE is not attempted); trigger presence is also checked in `test_migrations_stage8.py`, and the archive tables have `test_archive_is_append_only`.

### 3.2 External reconciliation interface [PROPOSAL, not implemented]
> **Phase 1 update (2026-12-12):** `POST /reports/reconciliation/external` (`external_reconciliation.py`) now compares a caller-supplied external statement with the ledger (matched, amount/direction/currency mismatch, missing on either side, duplicates). The matching-pass design below is otherwise still a proposal, and there is no live bank or gateway feed.
Accept bank/custodian confirmations only as signed documents (detached signature verified against a pinned public key) submitted
by a role that cannot post to the ledger; store them in an append-only table with their hash; compare confirmed balance with the
ledger balance of the custodian account and open a discrepancy case when they differ. Two-person approval for large balances.

### 3.3 Anomaly detection [PARTIAL]
`anomaly_service.py` runs 14 checks: unbalanced journals, duplicate keys, orphan entries, currency mismatch, reversal anomalies and
(opt-in) `LARGE_ROUND_AMOUNT`. **Not implemented:** after-hours postings and "user rarely touches this account" heuristics, which the
PDF asks about.
> **Phase 1 update (2026-12-12):** the after-hours (`AFTER_HOURS_ENTRY`) and unusual-account (`UNUSUAL_ACCOUNT_ACTIVITY`) heuristics are now implemented in `anomaly_service` as opt-in review prompts; the sentence above is historical.

### 3.4 Tamper-evident export for a period [PARTIAL]
Implemented: date-filtered chain verification (`/audit/verify?from_date&to_date`), account statements and CSV, and cold monthly
exports as gzip CSV with a SHA-256 manifest, verified and restorable (`test_cold_export_is_deterministic_verifiable_and_gated`,
`test_cold_file_corruption_is_detected`, `test_restore_rebuilds_a_lost_warm_partition_from_cold_file`). **[PROPOSAL]:** sign the manifest
with an offline key and publish the chain head hash to an external write-once store at each close.

---
## Case Study 4: concurrent refund vulnerability (p.40)

### 4.1 Reproducing the race
* **With controls [IMPLEMENTED]:** `test_refunds.py::test_concurrent_double_refund_results_in_exactly_one`,
  `test_concurrent_partial_refunds_never_exceed_original`, `test_concurrent_refund_and_reversal_cannot_both_win`;
  `test_stress_stage8.py::test_concurrent_refund_and_reversal_race_many_originals` (32 jobs over 8 payments: 12 succeeded, 20 rejected).
* **Without controls: NOT IMPLEMENTED.** The repository has no test of an unprotected refund path demonstrating INR 10,000 returned.
  This half of the PDF's question is open (remediation item).

### 4.2 Pessimistic locking vs SERIALIZABLE
Pessimistic (what the code does; `refund_service.py` and handlers lock the original journal):
```sql
BEGIN;
SELECT * FROM journal_transactions WHERE journal_id = :original FOR UPDATE;   -- second refund waits here
-- derive already-refunded from the ledger (4.3), compare, insert refund journal
COMMIT;
```
SERIALIZABLE **[PROPOSAL, not implemented]**:
```sql
BEGIN ISOLATION LEVEL SERIALIZABLE;
-- same read of already-refunded, same insert
COMMIT;   -- one of two concurrent transactions fails with SQLSTATE 40001 and must be retried
```
Trade-offs: locking blocks but never fails spuriously and is simple to reason about; SERIALIZABLE needs a retry loop, may abort unrelated
transactions under contention, but needs no explicit lock choreography. We chose locking (ADR-002).

### 4.3 Refund ledger pattern [IMPLEMENTED]
The refunded total is never a stored counter; it is derived from immutable entries (`transactions/common.returned_principal`):
```sql
SELECT COALESCE(SUM(l.amount), 0)
FROM ledger_entries l JOIN journal_transactions j ON j.journal_id = l.journal_id
WHERE l.account_id = :payer_wallet AND l.entry_type = 'DEBIT'
  AND l.reference_id = :original_journal AND j.status = 'POSTED'
  AND j.transaction_type = ANY(:return_types)
  AND COALESCE(l.metadata->>'component','PRINCIPAL') = 'PRINCIPAL'
  AND NOT EXISTS (SELECT 1 FROM journal_transactions r
        WHERE r.transaction_type='REVERSAL' AND r.status='POSTED' AND r.reference_id = j.journal_id);
```
Tests: `test_total_refunds_never_exceed_original`, `test_reversed_refund_reopens_the_refundable_amount`,
`test_chargeback_and_refund_share_one_cap`.

### 4.4 Refund-ratio circuit breaker [PROPOSAL, not implemented]
Keep a rolling count of refunded amount over original amount per merchant and globally (derivable with the query above); when the ratio over a
window exceeds a configurable threshold, open a breaker that rejects new refunds with 503 until an operator resets it. The existing breaker
(`utils/circuit_breaker.py`) protects only the FX provider.

---
## Case Study 5: SVB liquidity blind spot (p.41-42)

### 5.1 Real-time liquidity dashboard
Balances are derived from the ledger the moment a journal commits, so there is no batch lag for balances **[IMPLEMENTED]**
(`/accounts/{id}/balance`, `/reports/account-balances`, `/reports/currency-exposure`). No dashboard, materialised view, cache or
event-driven balance update exists. **[PROPOSAL]:** a materialised per-currency position view refreshed from the incremental snapshots,
fronted by a short-TTL cache. Sub-second at millions of rows is *not* demonstrated; the balance sheet over 500,000 entries took 308-362 ms
and is O(entries) (`docs/performance.md`).

### 5.2 Spike of 10,000 withdrawals per minute
About 167 per second. Measured here: roughly 23 postings per second (about 1,400 per minute) on a laptop through one chain lock, so this
target is **not met** by the current design. Implemented mitigations: an admission gate (`NOVAPAY_MAX_CONCURRENT_TRANSACTIONS`) and a connect timeout.
**Not implemented:** queueing, rate limiting (no HTTP 429 anywhere), priorities. **[PROPOSAL]:** accept withdrawals into a durable queue with per-account
ordering, sharded chains, and priority for small retail withdrawals.
> **Phase 1 update (2026-12-12):** HTTP 429 rate limiting (in-process token bucket) and a retry queue with a dead-letter queue now exist; priorities, durable per-account queues for withdrawals and sharded chains remain proposals, and the 100-user throughput target is still not met.

### 5.3 Nightly liquidity stress test [PROPOSAL, not implemented]
Nightly job on a restored copy: create withdrawals totalling 40% of customer wallet balances, run them through the real API, then run the integrity battery
(chain, trial balance, snapshots, negative balances). The stress tests (`test_stress_stage8.py`) provide the integrity battery but not this scenario.

### 5.4 Early-warning on outflow/inflow ratios [PROPOSAL, not implemented]
Query debits to customer wallets versus credits over rolling 1 h, 4 h and 24 h windows (index `idx_ledger_account_effective_chain` and `effective_date` support this),
alert when the ratio crosses thresholds set by Treasury.

### 5.5 Regulatory reconstruction and export format [PARTIAL]
Schema: every entry carries journal id, account, amount, currency, effective and posted timestamps, creator, request id (via the journal), previous hash and hash,
so a period can be reconstructed. Implemented export: CSV statements and the gzip-CSV cold export with SHA-256 manifest; integrity is proven by re-running chain
verification over the exported range. The default format is CSV; Parquet is available as an option (`--format parquet`, see `docs/archival.md`; the object-store deviation is recorded in `docs/submission-notes.md`). No single endpoint produces a
"complete regulatory export" bundle.
