# ADR-005: Per-user API idempotency on top of a global ledger key

**Status:** Accepted

## Context
Spec A9 requires per-user idempotency keys, 24-hour validity, stored responses,
HTTP 409 on a key reused with a different body, and exactly-once posting under
retries and concurrency. The ledger already enforces a *global*
`UNIQUE(journal_transactions.idempotency_key)`, and every ledger entry derives
its own key from it and is covered by the SHA-256 hash chain.

## Decision
* New table `idempotency_keys` (migration 008), `UNIQUE(user_id, idempotency_key)`.
* The ledger key is `"<user>:<client key>:g<generation>"`. Identical client keys
  from different users therefore map to different ledger keys; the global
  constraint stays untouched as the integrity backstop (no change to ledger rows
  or hash format).
* **Protocol:** a bookkeeping session INSERTs the key row and keeps that
  transaction open for the whole request, while a *separate* session posts the
  journal. A concurrent duplicate blocks on the unique-index insert until the
  owner commits, then replays the stored response (HTTP 200,
  `Idempotent-Replayed: true`). If the owner crashes, its row rolls back and the
  duplicate becomes the new owner; the global ledger key still prevents a double
  posting if the journal had already committed.
* Same key + same body: stored response. Same key + different body: 409.
  FAILED requests (e.g. insufficient balance) may be retried with the same key
  and body. Schema/handler validation errors do not consume the key.
* Request hash = SHA-256 of canonical JSON of `{endpoint, body}`.

## Deviations from the letter of A9 (same intent)
1. A partial unique index `WHERE expires_at > NOW()` is impossible in PostgreSQL
   (`NOW()` is not immutable). Expiry is implemented by rotating `generation`
   when an expired key is reused, which also yields a fresh ledger key.
2. `PROCESSING` is never visible to other sessions (the row is uncommitted until
   it is `COMPLETED`/`FAILED`), so the "stale PROCESSING cleanup job" of A9.3 is
   unnecessary: a crashed process cannot leave a committed PROCESSING row.
   Abandoned rows, if any, are treated as retryable.

## Consequences
Each in-flight request uses two DB connections, so an admission gate
(`MAX_CONCURRENT_TRANSACTIONS`, default 20) plus a pool of 20+30 prevents
hold-and-wait pool starvation. A regression test drives 60 concurrent callers.

## Rollback
`DROP TABLE idempotency_keys;` — bookkeeping only; the ledger keeps its own key.

> **Update (Phase 1):** the specification (A9.3) requires a background job that marks stale PROCESSING keys FAILED. It is implemented (`ops_jobs.cleanup_stale_processing`, `scripts/ops_worker.py`) as the safety net described above - on a healthy system it finds nothing, because a PROCESSING row is never committed. See ADR-010.
