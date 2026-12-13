# Crash-recovery evidence (P1 Step 2 Stage 7)

What happens when a worker process dies in the middle of a transaction request, derived from the real transaction
boundaries and measured with real operating-system process termination. Test code: `tests/integration/test_crash_recovery_p1.py`,
`crash_worker.py`, `crash_support.py`. Decision record: ADR-008 Decision 4. Numbers below are from the captured run
(`NOVAPAY_CRASH_EVIDENCE_FILE`); every row is read through a fresh connection, so uncommitted work is correctly invisible.

## What is real and what is simulated
* **Real:** each scenario runs `transaction_executor.process_transaction` (the function the `POST /api/v1/transactions`
  route calls) in a separate Python process, pauses it at a lifecycle point, and ends it with `Popen.kill()`
  (TerminateProcess on Windows, SIGKILL on Linux). No `finally`, rollback hook or `atexit` runs in the victim; only
  PostgreSQL cleans up (it rolls back the dead connection's open transactions).
* **Simulated, labelled as such:** `exception_before_commit` raises an exception so the application's own rollback runs
  (a contrast, not a kill). Older tests in `test_idempotency_p1.py` also simulate by exception.
* **Not covered:** the HTTP layer (uvicorn is not killed). "The client never receives the response" is modelled as "the
  worker printed no result line".
* **Isolation:** every kill runs against the disposable database `novapay_crash_p1` (created by `CREATE DATABASE` only if
  absent, migrated and seeded, never dropped or truncated). The worker refuses to start against any database not named
  `novapay_crash_*` (tested against `novapay` and `novapay_test`).

## The transaction boundaries (why the outcomes are what they are)
1. A bookkeeping session INSERTs the `idempotency_keys` row (`PROCESSING`) and keeps that transaction **open** for the whole request.
2. A separate work session builds the entries and `post_transaction` **commits the journal on its own**.
3. The bookkeeping row is set `COMPLETED`/`FAILED` and **committed last**.

So a `PROCESSING` row is never committed: a duplicate blocks on the unique index until the owner commits or dies. The
only cross-session durable fact that can exist without a bookkeeping row is a committed journal (kill between 2 and 3).
The ledger key `<user>:<key>:g<generation>` is globally unique and is the backstop against a second posting.

## Results: P2P transfer INR 100.00, sender balance 1,000.00
| Kill point | Persisted at kill | Key state | Journals / entries | Balances (sender, recipient) | Retry with the same key |
|---|---|---|---|---|---|
| after PROCESSING insert | nothing (row was uncommitted) | none | 0 / 0 | 1000, 0 | 201, posts once; replay 200 |
| before COMMIT (entries written and chained) | nothing; chain head unchanged | none | 0 / 0 | 1000, 0 | 201, posts once; positions contiguous (head +2) |
| after journal COMMIT | journal POSTED, 2 entries | none (lost with the process) | 1 / 2 | 900, 100 | **200 + `Idempotent-Replayed`** returning the **existing** journal (identified by its stored request hash; not a new posting); entries total unchanged; key becomes COMPLETED; next replay 200 |
| after bookkeeping COMMIT | journal and COMPLETED key | COMPLETED | 1 / 2 | 900, 100 | 200 replayed with the stored response; nothing new posted |

In every row: debits equal credits per currency (100.0000 / 100.0000), and the whole-ledger hash verification of the
disposable database is `VERIFIED` with 0 failed checks before, during, after the kill and after the retry.

## Defect found by the kill test, and its fix (superseded by the persisted request hash)
For a transaction type with a one-shot guard (bill payment), killing the worker after the journal commit and retrying the
same key returned **422 `BILL_ALREADY_PAID`** and stored the key as FAILED/REJECTED, although the payment had posted
(balance 1000 to 750). Cause: `_execute` ran `handler.check_limits` before `post_transaction` could recognise its own journal, so
the guard tripped over the request's own posting (the same applies to `ALREADY_BILLED`, `PROMO_ALREADY_USED`,
`ALREADY_REVALUED`). **No money moved twice**; the client was told the wrong thing and the wrong state was stored.

The first fix skipped `check_limits` for the request's own ledger key but still ran `handler.build` first and lost the request identity with the
rolled-back key row. It is replaced by **migration 026**: `journal_transactions.request_hash` (write-once) is committed with the journal, and after
ownership of the key is established the journal under the exact ledger key is looked up **before** anything is rebuilt:

| Retry after a kill between the journal commit and the bookkeeping commit | Result |
|---|---|
| same key, same body | journal identified by hash, **no `build`/`check_limits` call** (the worker is run with `--forbid-build`), 200 + `Idempotent-Replayed`, key COMPLETED, no new entries, chain head unchanged |
| same key, changed amount (or any changed field, even one that never reaches the ledger) | 409 `IDEMPOTENCY_CONFLICT`; journal, entries, balances and original hash unchanged; **no key row persisted**, so the original request still recovers afterwards |
| FX conversion, rate moved after the commit | adopted at the original rate, no rebuild; a new key is a new conversion at the new rate |
| bill payment, bill now paid by this very request | adopted; a **different key** for the same bill is still `422 BILL_ALREADY_PAID`; paid once |
| legacy journal (NULL hash, emulated with `--legacy-null-hash`) | not adopted blindly: rebuilt, every entry verified, one-shot guards skipped for this key only, returned as a 200 replay; hash stays NULL; a changed request is 409 |
| 4 identical + 2 changed concurrent retries | the 4 get 200 replay of the same journal, the 2 get 409; exactly 1 journal, 1 COMPLETED key |

Follow-up fixes after the review of `f838602` (each reproduced as a failing test first, then fixed): (1) a changed retry against a **legacy** journal
used to commit a FAILED row with the retry's hash, so the original request got 409 until expiry; it now persists nothing and the original recovers
immediately (conflict path and `handler.build` rejection path). (2) adoption did not check ownership: a colliding ledger key (`V` + `b:c` vs `V:b` + `c`) with an
identical body returned the victim's journal to another user; adoption now compares `created_by` and `transaction_type` first (409, nothing disclosed, nothing persisted)
and a client key containing `:` is rejected with 400.

Integrity: an UPDATE that changes `request_hash` (value to other, to NULL, or NULL to value on a legacy journal) is rejected by the trigger; the
ledger immutability triggers are enabled and still reject UPDATE/DELETE of entries. The migration is also exercised in a rolled-back scratch
schema (idempotent, existing rows stay NULL, format check, write-once). Tests: `test_request_hash_recovery_p1.py`, `test_crash_recovery_p1.py`.
Weaknesses of the first fix and their closure: W1 (build before bypass) and W5 (adoption reported as 201) by the hash-first order and the 200 replay;
W2 (only P2P/bill tested) by handler-independent recovery plus the FX test; W3 (hash lost) by the persisted hash; W4 (key poisoned) by persisting no row on a mismatch.
Limit: legacy journals (see ADR-008 Decision 4).

## Stale PROCESSING keys
* **Can a committed stale PROCESSING row occur through this code? No.** Across all kill points no PROCESSING row was
  ever visible to another connection, and the existing test database holds 81,563 COMPLETED and 7,291 FAILED keys and
  0 PROCESSING. Therefore **no cleanup job is added** (nothing for it to clean).
* **If one exists anyway** (legacy data, manual action; synthesised in the tests with user ids `SYN*`):
  `transaction_executor.stale_processing_keys(db, older_than_seconds)` lists it (read-only). A retry of the same request
  takes it over under its row lock, keeps generation 1 and the same ledger key, posts once and completes it.
* **Live PROCESSING is not taken over:** while the owner is paused with its uncommitted key, a duplicate worker blocks
  (`pg_stat_activity` wait event type `Lock`, no result, no journal). When the owner finishes the duplicate gets 200 replayed
  (one journal); when the owner is killed instead, the duplicate becomes the owner and posts exactly once.
* **Concurrent recovery:** 4 workers racing on a stale key: one 201, three 200 replays, 1 journal, balances correct. 4 workers
  retrying after a post-commit crash: one 201, three 200, 1 journal, entries total unchanged (150 before and after).
* **A completed request is never posted again** by replays or concurrent duplicates inside the idempotency window.

## Known limit (by design, not crash related)
After `expires_at` (24 h, spec A9) a reused key starts generation 2 with its own ledger key `...:g2` and posts again.
Shown in `test_after_the_24h_window_the_same_key_is_by_design_a_new_request`. Clients must not reuse keys beyond the window.

## Failure handling and classification
A rejected request (insufficient balance) stores FAILED with `failure_class=REJECTED`, posts nothing, and can be retried
with the same key after the cause is fixed (key becomes COMPLETED, generation unchanged, failure fields cleared). An
unexpected exception (simulated) leaves no key and no journal.
