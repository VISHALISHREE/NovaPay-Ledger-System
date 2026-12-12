# ADR-010: Resilience and graceful degradation

**Status:** Accepted and implemented (Phase 1, migrations 027-029).  **Specification:** A9.3, A10.1, A10.4, A10.5, A3.3.

## Decisions

### Rate limiting (A10.1 "429")
A per-identity token bucket (`app/rate_limit.py`): `NOVAPAY_RATE_LIMIT_PER_MINUTE` (default 3000) with a burst of `NOVAPAY_RATE_LIMIT_BURST`
(500); `0` disables it. The identity is the authenticated actor (`X-User-Id`; in jwt mode the auth middleware has already replaced it with
the verified subject), otherwise the client address. The response is the structured error `RATE_LIMITED` / `TXN_4290` with `Retry-After`;
`/api/v1/health` is never limited. State is per API process, so the effective limit is per worker; a gateway limiter is still recommended.

### Circuit breakers for the three dependencies (A10.4)
`app/integrations.py` defines the **payment gateway**, the **bank-transfer API** and (existing) the **FX rate provider**, each behind a
`CircuitBreaker` (5 failures in 60 s opens it; 30 s cool-down; one half-open probe). The repository has no real gateway, bank or rate feed,
so each dependency is a small interface with a **simulated default implementation** (`NOVAPAY_GATEWAY_MODE=down` / `NOVAPAY_BANK_MODE=down`
make it fail) and `set_gateway_provider` / `set_bank_provider` / `fx_service.set_rate_provider` replace it with a real client. An open
breaker rejects immediately with HTTP 503 `SERVICE_UNAVAILABLE` + `Retry-After` without calling the dependency.
* Card deposits (type 2) and online merchant payments (type 6) call the gateway.
* Withdrawals (type 3), the closure sweep (type 20) and merchant settlement call the bank-transfer API **inside the posting transaction**
  (`finalize`), so a bank failure rolls the whole posting back (503, nothing half-posted); the ledger journal id is the bank reference.

### Payment retry queue and dead-letter queue (A10.5)
Gateway down + a queueable type -> the request is stored in `payment_retry_queue` in the same transaction as the retryable idempotency row,
and the client gets HTTP **202** `QUEUED` (the same answer on a repeated request with the same key; 409 for a different body). The ops worker
(`scripts/ops_worker.py`, compose profile `worker`) re-runs each due entry through the NORMAL pipeline with the same key (exactly-once, all
rules apply) using exponential back-off. After `NOVAPAY_GATEWAY_RETRY_MAX_ATTEMPTS` (5) or a definitive business rejection the entry becomes
**DEAD**, a `dead_letter_queue` row is written, a CRITICAL ops alert is raised, and an administrator can requeue or discard it
(`/api/v1/admin/dead-letters`).

### Cached FX fallback (A10.5)
If a rate provider is configured and a rate is stale/expired, one refresh is attempted through the breaker. If the provider is down the most
recent cached snapshot is used **only** when it is younger than `NOVAPAY_FX_FALLBACK_MAX_AGE_HOURS` (24), with an explicit warning in the
response (`warnings`), the wider spread (`+NOVAPAY_FX_FALLBACK_EXTRA_SPREAD`, 1%) recorded on the conversion, and `rate_fallback` metadata on
the entries. A rate that is missing, not yet valid, or too old is still refused; a pinned stale snapshot is refused unless the provider is down.

### Hash-chain quarantine and alerting (A10.5)
The ledger is immutable, so "quarantine" is a record: a failed verification of an entry writes `quarantined_entries` (one active row per chain
position), raises a CRITICAL `ops_alerts` row (one per position, deduplicated) and a structured ERROR log line, and the health endpoint
reports the count. **Posting continues**: it appends to the chain head and never re-verifies history. `POST /admin/quarantine/scan` and
`ops_worker.py scan` run it; an operator releases a quarantine with a note after investigating.

### Read-only mode (A10.5)
`system_settings.mode` (NORMAL | READ_ONLY) is shared by every worker (`PUT /admin/mode`); `NOVAPAY_READ_ONLY=true` forces it. In READ_ONLY every
POST/PUT/PATCH/DELETE outside `/admin` returns 503 `TXN_5031` + `Retry-After`, while balances, statements and reports keep working.

### Stale PROCESSING keys (A9.3)
ADR-005/008 showed a PROCESSING row is never committed, so none appears in practice. The specification still requires a background job, so
`ops_jobs.cleanup_stale_processing` marks committed PROCESSING rows older than 5 minutes FAILED (retryable) and the ops worker runs it. It is
the safety net for legacy or manual rows and is tested by creating such a row on purpose.

### Persisted lifecycle (A4.1) and reversals table (A5.3)
`transaction_lifecycle_events` stores INITIATED -> PROCESSING -> POSTED | FAILED, INITIATED -> REJECTED, POSTED -> REVERSAL_PENDING ->
REVERSED, with a NULL-safe CHECK that allows only those transitions and an append-only trigger. `reversals` has `UNIQUE
(original_transaction_id, reversal_idempotency_key)`. Both are written in the same transaction as the work they describe.

## Consequences and limits

* Dependencies are simulated; what is tested is the resilience behaviour around them, not a vendor.
* The retry queue needs the ops worker to run (`docker compose --profile worker up -d worker`); without it queued payments wait.
* Rate limiting, metrics and breaker state are per process.
* Everything is additive; rollback of 027-029 is `DROP TABLE` / restore `DEFAULT gen_random_uuid()` (headers of the migrations).
