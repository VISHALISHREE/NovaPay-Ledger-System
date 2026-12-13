# Part C: case study analyses (PDF pp.37-42)

Every answer is tagged so implemented behaviour is never confused with design intent:

* **[IMPLEMENTED]** exists in the repository; a file and/or test is cited.
* **[PARTIAL]** a smaller form exists; the gap is stated.
* **[PROPOSAL]** a design argument only. **Nothing tagged PROPOSAL is built or tested.**

> **Phase 2 (2026-12-12):** this file was rewritten against the code. Where the PDF asks for application functionality, it is now built and tested
> (new tests are `backend/tests/test_part_c_*_phase2.py`); text that still says PROPOSAL really is unbuilt. Test results are in `docs/compliance/phase2-matrix.md`.

Facts about the real companies come from the PDF's case descriptions; they were not independently researched.

---
## Case Study 1: Paytm Payments Bank reconciliation (p.37)

### 1.1 Schema choices to prevent reconciliation delays at 10 million transactions/day
Ten million per day is about 116 postings per second on average and several times that at peak.
* **Partitioning [IMPLEMENTED]:** since migration 030 (ADR-009) `ledger_entries` is natively range-partitioned by `effective_date` (monthly
  partitions + a DEFAULT partition; primary key `(entry_id, effective_date)`), date-range queries are pruned (tested with `EXPLAIN`) and cold
  months can be detached. The global hash chain is kept, so `chain_position` and the idempotency key stay globally unique through side tables.
  At 10 M/day a single global chain row would still be the bottleneck (about 23 postings/s measured, `docs/performance.md`), so one chain per
  shard plus a periodic root hash over shard heads remains a **[PROPOSAL]**.
* **Indexing [IMPLEMENTED]:** covering index `(account_id, effective_date, chain_position) INCLUDE (entry_type, amount, journal_id)`
  (migration 020). Measured on 500,000 synthetic entries: trial balance 9.9 ms before and 3.8 ms after the query rewrite; hot-account
  statement page 314.9 ms to 140.8 ms (`docs/performance.md` section 2). These are synthetic single-machine numbers.
* **Batch processing [IMPLEMENTED]:** derived `balance_snapshots` are maintained incrementally so a trial balance need not scan the
  ledger; snapshot sets give point-in-time totals; the end-of-day merchant settlement run is batch-based (`settlement_service.py`, Phase 1).

### 1.2 Detecting trial-balance discrepancies within minutes of end of day [IMPLEMENTED]
* `GET /api/v1/trial-balance/reconciliation` compares the ledger trial balance with the snapshots; `POST .../runs` records the result in
  `system_checks`; `/api/v1/health` shows the last verification; `scripts/verify_hashes.py` verifies the chain.
* **Phase 2:** the scheduler's end-of-day job (`scheduled_jobs.py`, 23:30 UTC, run once per day by the `job_runs` guard) now raises a
  **CRITICAL `TRIAL_BALANCE` alert** (dedupe key `trial-balance-<date>`) the moment the trial balance is unbalanced and then re-raises, so the
  failure is both an alert and a failed job run. Test: `test_part_c_monitoring_phase2.py::test_unbalanced_end_of_day_trial_balance_raises_a_critical_alert_and_fails_the_job` (the job alerts and fails)
  and `test_end_of_day_job_is_scheduled_minutes_after_the_cut_off_and_balanced_runs_raise_no_alert`.
* Limit: "within minutes" is a schedule choice (`HH:MM` in the job registry); there is no pager integration - alerts appear in `/admin/alerts`.

### 1.3 Journal-entry standardisation across teams [IMPLEMENTED]
Paytm's problem was teams inventing entry shapes. Two layers now stop that:
* **One registry and one posting function** (`transactions/base.py` `REGISTRY`; `ledger_service.post_transaction`): balanced debits/credits per
  currency, account/currency validity, idempotency and the hash chain.
* **Phase 2: a machine-checked posting standard** (`services/posting_standards.py`) that the transaction executor applies to every journal a
  handler builds, *before* it is posted: **S1** at least two lines; **S2** every line has a narrative and `reference_type` equal to the transaction
  type; **S3** per currency, the net change of customer wallets equals the net change of the customer-liability account 2001 (the ADR-006
  invariant, enforced per journal so it can never drift); **S4** `metadata.component` comes from a reviewed vocabulary; **S5** a transaction type may
  only touch the system accounts in its catalogue entry (REVERSAL, which mirrors any original, is exempt). A violation is a programming error:
  `500 POSTING_STANDARD_VIOLATION`, nothing posted. Mode `NOVAPAY_POSTING_STANDARDS=enforce|warn|off` (default enforce).
* Tests: `test_part_c_posting_standards_phase2.py` (14: each rule, enforce/warn/off, fail-closed on an unknown mode, catalogue equals the handler
  registry, executor rejects a non-conforming journal and posts nothing, history audit has 0 violations); all 20 types still post under enforcement
  (`test_type_matrix_p1.py`, `test_random_all_types_p1.py`, and the other executor suites passed with the gate on).
* Limits: S2 applies to new postings only; 1,444 historical test-funding journals in the isolated test database have no narrative and, because ledger rows
  are immutable, are reported as `legacy_unlabelled`, not violations. Raw `post_transaction` callers (test setup, scripts) bypass the executor and
  therefore the standard.

### 1.4 Reconciliation engine against NPCI UPI settlement files [IMPLEMENTED against a file format of our own definition]
`POST /api/v1/reports/reconciliation/upi` (`services/upi_reconciliation.py`, admin only, read-only, never posts) takes a parsed settlement file
(`{"items": [{rrn, txn_id?, amount, currency, direction, timestamp}]}`; the real NPCI file layout is not public in the PDF, so the field set is an assumption)
and matches it against ledger principal movements in passes: (1) **key** - RRN / txn id / journal id, with `KEY_MATCH_AMOUNT|DIRECTION|CURRENCY_MISMATCH`
reported when the key matches but the content does not; (2) **amount + direction + currency within `window_minutes`**, one-to-one, nearest in time first;
ties are never guessed - they stay as exceptions; (3) **grouped**, 2-4 ledger movements summing to one external line; (4) **aged exceptions** -
`MISSING_IN_LEDGER`, `MISSING_IN_EXTERNAL`, `DUPLICATE_EXTERNAL_REFERENCE`, bucketed <24 h / 1-3 d / >3 d, oldest first. The ledger is never edited; a
discrepancy is corrected by a new, reviewed journal. Tests: `test_part_c_upi_reconciliation_phase2.py` (16). There is no live NPCI connection.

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

### 2.3 Detecting FX holding discrepancies [IMPLEMENTED]
`services/fx_monitor.py`, `GET /admin/fx-monitor`, `POST /admin/fx-monitor/run`, and a scheduled report-only job `fx_holding_monitor` (23:40 UTC):
* **Liability drift** - per currency, account 2001 minus customer wallets must be exactly 0 (everything is `Decimal`); any non-zero value is a **CRITICAL** alert.
* **Rounding residue** - per day and target currency, booked amounts versus the exact `source_amount x applied_rate` from `fx_conversions`; a daily
  residue at or above `NOVAPAY_FX_ROUNDING_ALERT_THRESHOLD` (default 1.0000) is a **WARNING**; a single conversion off by more than half a 4-dp unit
  (0.00005) is **CRITICAL**. Alerts are deduplicated per kind/currency/day.
* Tests: `test_part_c_monitoring_phase2.py` (drift, residue bounded by half a unit, thresholds, CRITICAL cases, admin endpoint). Existing:
  per-currency trial balance, `currency-exposure`, ADR-006 invariant in the stress battery.

### 2.4 Rounding reconciliation entry [MEASUREMENT IMPLEMENTED; POSTING REMAINS A PROPOSAL]
There is no rounding account in the chart of accounts. Phase 2 implements the *measurement* (2.3: per-conversion and per-day residue, reported and alerted)
and deliberately does **not** post it: a residue journal would change the FX holding balance that revaluation and realised P&L read (ADR-007), so it needs
accounting sign-off. **[PROPOSAL]** a `ROUNDING_DIFFERENCE` account; at end of day post one balanced journal moving the net sub-unit residue into it,
so auditors see the residue explicitly. Because each conversion is booked at its rounded amount on both sides, no residue is currently unaccounted
for - the residue is a presentation difference against the exact product, not a ledger imbalance.

---
## Case Study 3: Wirecard audit-trail failure (p.39)

### 3.1 How hash chaining prevents backdating [IMPLEMENTED]
Each entry's SHA-256 covers its content and the previous entry's hash; `chain_position` is gapless and unique and the chain head is
kept in `ledger_chain_state`. Changing or inserting an old entry changes every later hash and breaks `GET /api/v1/audit/verify` at the exact
position. UPDATE/DELETE are blocked by triggers (migration 003). Tests: `test_audit_stage6.py` (`test_modified_amount_detected`,
`test_missing_entry_detected`, `test_incorrect_chain_position_detected`, `test_date_filtered_slice_detects_tampering_at_boundary`).
Limit: a database owner who can disable triggers **and** rewrite all hashes could forge a consistent chain; the head hash should be
anchored externally (see 3.4). Since P1, `test_ledger_immutability_p1.py` executes an UPDATE and a DELETE against the hot `ledger_entries` table and asserts both are rejected with the row unchanged (TRUNCATE is not attempted); trigger presence is also checked in `test_migrations_stage8.py`, and the archive tables have `test_archive_is_append_only`.

### 3.2 External reconciliation interface [IMPLEMENTED with HMAC; asymmetric signatures are a proposal]
* **Statement reconciliation** (Phase 1): `POST /reports/reconciliation/external` compares a supplied bank/gateway statement with the ledger.
* **Signed third-party balance confirmations** (Phase 2, migration 035, `services/balance_confirmations.py`, `/confirmations`): a custodian's confirmed
  balance for a *system* account is accepted only with an HMAC-SHA256 signature over a canonical message, made with a key **pinned in server configuration**
  (`NOVAPAY_CONFIRMATION_KEYS`) per custodian and key id. Unknown custodian/key, wrong signature, an altered field, or another custodian's key are stored as
  `REJECTED_SIGNATURE` (the attempt is itself evidence) and raise a CRITICAL security alert; a verified document hash can be accepted once (replay -> 409).
  The ledger balance is computed by the server from the immutable ledger and compared; a difference opens a deduplicated CRITICAL discrepancy alert.
  The submitter only records a document and can never post; a confirmed balance at or above `NOVAPAY_CONFIRMATION_LARGE_THRESHOLD` (default 1,000,000)
  becomes ACCEPTED only after **two distinct approvers, neither the submitter**; one rejection rejects. Both tables are append-only (triggers); status is derived.
* Tests: `test_part_c_confirmations_phase2.py` (14). **Limits:** HMAC is a shared secret, so whoever holds the key could forge a confirmation; the production
  design is a detached asymmetric signature verified against a pinned public key, which needs the `cryptography` package this deployment does not ship.
  There is no live custodian feed, and the ledger has no bank-cash account, so confirmations are tied to whichever system account the operator names.

### 3.3 Anomaly detection [PARTIAL]
`anomaly_service.py` runs 14 checks: unbalanced journals, duplicate keys, orphan entries, currency mismatch, reversal anomalies and
(opt-in) `LARGE_ROUND_AMOUNT`. **Not implemented:** after-hours postings and "user rarely touches this account" heuristics, which the
PDF asks about.
> **Phase 1 update (2026-12-12):** the after-hours (`AFTER_HOURS_ENTRY`) and unusual-account (`UNUSUAL_ACCOUNT_ACTIVITY`) heuristics are now implemented in `anomaly_service` as opt-in review prompts; the sentence above is historical.

### 3.4 Tamper-evident export for a period [IMPLEMENTED]
`GET /api/v1/audit/export?from_date&to_date` (admin) and `scripts/ledger_export.py export|verify` (`services/ledger_export.py`) produce a bundle of
`{manifest, entries}`: every entry in the **contiguous chain-position span** covering the period (so the chain can be verified inside the bundle), the anchor
hash before the span, the chain head, an `entries_sha256` digest, the server's own verification result and, when `NOVAPAY_EXPORT_SIGNING_KEY` is set, an
HMAC-SHA256 signature. `verify` runs **offline**: it recomputes every entry hash, checks every link, the digest and the signature and names the first failing
position. Tests (`test_part_c_export_phase2.py`, 11): amount tampering, backdated date, deleted/reordered entry, forged manifest/wrong key, recomputed
digest, empty and oversize (> `NOVAPAY_EXPORT_MAX_ENTRIES`, 250,000 -> 422) periods, admin-only, CLI round trip. Existing: date-filtered chain verification, statements/CSV,
gzip-CSV/Parquet cold export with manifest. **Limit:** an HMAC proves integrity only to a holder of the key; publishing the chain head to an external
write-once store at each close (and asymmetric signing) remain **[PROPOSAL]**.

---
## Case Study 4: concurrent refund vulnerability (p.40)

### 4.1 Reproducing the race [IMPLEMENTED, both halves]
* **With controls:** `test_refunds.py::test_concurrent_double_refund_results_in_exactly_one`, `test_concurrent_partial_refunds_never_exceed_original`,
  `test_concurrent_refund_and_reversal_cannot_both_win`; `test_stress_stage8.py::test_concurrent_refund_and_reversal_race_many_originals`.
* **Without controls (Phase 2):** `test_part_c_case_studies_phase2.py` builds a throw-away schema `c4_demo` (never the ledger) with a deliberately naive
  refund routine - read the refunded total, check `<= original`, insert, no lock - and two concurrent requests each refunding the full INR 5,000 of a single INR 5,000
  payment (`test_without_controls_two_concurrent_refunds_pay_out_twice`): both pass the check and **INR 10,000 is paid out**, INR 5,000 more than the payment. The same scenario against the real ledger refunds exactly once. Also
  `test_float_fails_where_decimal_is_exact_for_jpy_to_kwd` reproduces 2.1 in code.

### 4.2 Pessimistic locking vs SERIALIZABLE [IMPLEMENTED: both executed and compared]
Pessimistic (what the code does; handlers lock the original journal):
```sql
BEGIN;
SELECT * FROM journal_transactions WHERE journal_id = :original FOR UPDATE;   -- second refund waits here
-- derive already-refunded from the ledger (4.3), compare, insert refund journal
COMMIT;
```
SERIALIZABLE (Phase 2, executed in the same demo schema):
```sql
BEGIN ISOLATION LEVEL SERIALIZABLE;
-- same read of already-refunded, same insert
COMMIT;   -- one of two concurrent transactions fails with SQLSTATE 40001 and must be retried
```
Tests show `FOR UPDATE` yields exactly one refund with the loser waiting, and SERIALIZABLE yields exactly one refund with the loser failing `40001`, which a
retry then correctly refuses. Trade-offs: locking blocks but never fails spuriously and is simple to reason about; SERIALIZABLE needs a retry loop and can
abort unrelated transactions under contention but needs no lock choreography. The production code keeps locking (ADR-002); SERIALIZABLE is demonstrated, not deployed.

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

### 4.4 Refund-ratio circuit breaker [IMPLEMENTED]
`services/refund_breaker.py`, called from the refund handlers' `check_limits` after the per-original cap checks. Per currency, the ratio is
**derived from the ledger** over a rolling `NOVAPAY_REFUND_BREAKER_WINDOW_MINUTES` (60): refunds (debits of REFUND_FULL/PARTIAL on the merchant liability 2002)
over payments (credits to 2002). If the window holds at least `_MIN_PAYMENTS` (50) payments and the ratio *including the refund being attempted* exceeds
`_RATIO` (0.75), the breaker trips: state `OPEN` persisted in `system_settings` (surviving restarts and shared across workers), a CRITICAL alert
(`refund-breaker-open`), and the request and every later refund get **503 SERVICE_UNAVAILABLE `TXN_5030` with `Retry-After`** until an operator calls
`POST /admin/refund-breaker/reset`. `GET /admin/refund-breaker` shows state and window volumes. Payments, reversals and chargebacks are unaffected.
Tests (`test_part_c_case_studies_phase2.py`): below threshold stays closed, trips/alerts/blocks/admin reset, minimum-payments and disabled switches, the
standard 503 error body. Limit: per merchant ratios are not tracked (currency-wide only); thresholds are illustrative, not tuned on real traffic.

---
## Case Study 5: SVB liquidity blind spot (p.41-42)

### 5.1 Real-time liquidity dashboard [IMPLEMENTED at test scale]
`services/liquidity_service.py`, `GET /admin/liquidity`: per currency - customer liability (2001), customer wallets, `liability_minus_wallets`, merchant
payable (2002), clearing (1010) - plus withdrawal/deposit/closure-sweep **flows over 1 h, 4 h and 24 h**, derived directly from the ledger with a short TTL cache.
Balances are visible the moment a journal commits. **The ledger has no bank-cash account, so "available cash" and "coverage ratio" are deliberately not
invented**; treasury would feed external cash positions in. Sub-second at millions of rows is not demonstrated (the balance sheet over 500,000 entries took 308-362 ms
and is O(entries), `docs/performance.md`).

### 5.2 Spike of 10,000 withdrawals per minute [DESCRIPTION; protections IMPLEMENTED, throughput target NOT MET, priorities PROPOSED]
10,000 per minute is about 167 postings per second. **This system does not achieve that.** Measured: roughly 23 postings/s on a developer laptop, because
every posting takes the single global hash-chain lock (`docs/performance.md`, ADR-002). No benchmark in this repository shows 10,000 withdrawals per minute, and none
is claimed. What follows describes how the ledger *behaves* under such a spike and how it would be extended to meet it, with each part tagged.

**Queuing**
* **[IMPLEMENTED] Bounded admission.** `POST /transactions` passes an in-process gate (`NOVAPAY_MAX_CONCURRENT_TRANSACTIONS`, default 20; a semaphore sized so two
  connections per request can never exhaust the database pool). Excess requests wait for a slot instead of piling onto the database, so a spike lengthens
  latency rather than causing lock storms or pool exhaustion. The wait is in memory per process and has no timeout or load shedding.
* **[IMPLEMENTED] Durable queue for dependency failures only.** If the bank-transfer or gateway dependency is down (breaker open, A10.5), the request is stored in
  `payment_retry_queue` and retried with back-off; after `NOVAPAY_GATEWAY_RETRY_MAX_ATTEMPTS` it moves to the `dead_letter_queue` with a CRITICAL alert. This is not a
  general withdrawal queue: a request that reaches a healthy engine is processed or rejected, never parked.
* **[PROPOSAL] Durable per-account withdrawal queue.** Accept the request, record it with its idempotency key (already unique per user), return 202 with a status
  URL, and let a worker pool drain per-account FIFO queues. Per-account ordering keeps balance checks deterministic; different accounts drain in parallel.

**Rate limiting**
* **[IMPLEMENTED] Per-identity token bucket** (`rate_limit.py`): `NOVAPAY_RATE_LIMIT_PER_MINUTE` tokens refill continuously (default 3,000) with a burst allowance
  (default 500). An empty bucket returns HTTP 429 `RATE_LIMITED` / `TXN_4290` with a `Retry-After` header (spec A10.1), health checks are exempt. It protects the ledger
  from one noisy client; it is per process, so a multi-instance deployment needs a shared limiter.
* **[IMPLEMENTED] Idempotent retries.** Clients that back off and retry with the same key never double-spend (A9), so shedding load with 429 is safe.
* **[PROPOSAL] Global and per-merchant limits** in a shared store, plus a lower limit for new or unverified accounts.

**Priority handling [PROPOSAL, not built]**
Today every request is equal and admitted in arrival order. The proposed scheme uses separate queues by class, served by weighted fair queuing with a reserved share
so no class starves:
1. Critical operations (reversals, refunds, account-closure sweeps, regulator-ordered holds) are never queued behind withdrawals.
2. Ordinary retail withdrawals up to the per-transaction limit.
3. Large or bulk withdrawals are served after class 2 and are the first to be delayed or asked to retry when depth passes a threshold.
Rules: aging (a waiting request gradually gains priority), a bounded depth per class with 429/503 and `Retry-After` beyond it, per-account FIFO inside every class,
and the existing liquidity early-warning (5.4) raising an alert when the 1-hour outflow ratio breaches its threshold so Treasury can tighten limits.

**What would be needed to reach the number [PROPOSAL]**
The bottleneck is the global chain, not the queue. Per-shard hash chains (for example 16 shards by account hash, with a periodic cross-shard checkpoint that links the
shard heads into one verifiable root) would let postings on different shards commit in parallel, together with batched commits and a connection pool sized for the
worker count. Each change affects the immutability and verification design (ADR-002, ADR-009) and would need a new benchmark before any throughput could be stated.
The nightly 40 % stress test (5.3) exercises many withdrawals through the real engine but at the measured rate.

### 5.3 Nightly liquidity stress test [IMPLEMENTED]
`services/liquidity_stress.py` and `scripts/liquidity_stress.py`: withdraws a fraction (default 40 %) of every selected wallet's balance **through the real
`process_transaction`** with a worker pool, then runs the integrity battery (trial balance, ADR-006 invariant, no negative wallets, hash chain). The CLI refuses
to run unless `--i-know-this-posts-withdrawals` is given and refuses any database named `novapay`; it is meant for a restored copy. Tests
(`test_part_c_monitoring_phase2.py`): 12 wallets x 40 % -> 12 posted, chain VERIFIED, each wallet keeps ~60 %; a wallet whose 40 % exceeds the per-transaction
maximum is counted `rejected_by_rule`, not an error; CLI refusals. The nightly *scheduling* on a restored copy is an operations task, not a registered job.

### 5.4 Early warning on outflow/inflow ratios [IMPLEMENTED]
`liquidity_service.evaluate` / `check_early_warning`, `POST /admin/liquidity/check`, and `ops_jobs.liquidity_tick` (throttled by `NOVAPAY_LIQUIDITY_CHECK_SECONDS`,
run from the ops worker cycle). Outflow/inflow ratio per currency over 1 h / 4 h / 24 h: WARNING at 3 / 2 / 1.5 and CRITICAL at 5 / 4 / 3 (configurable `NOVAPAY_LIQUIDITY_*`),
ignored below a minimum outflow (10,000), plus a **RUN_ON_DEPOSITS** signal when 24 h outflow exceeds 40 % of customer liability. Alerts are deduplicated.
Thresholds are illustrative and should be set by Treasury.

### 5.5 Regulatory reconstruction and export format [IMPLEMENTED]
Every entry carries journal id, account, amount, currency, effective and posted timestamps, creator, previous hash and hash. `GET /audit/export` and
`scripts/ledger_export.py` (3.4) give a single verifiable regulatory bundle for any period; CSV statements and the cold gzip-CSV/Parquet export remain for archives.
