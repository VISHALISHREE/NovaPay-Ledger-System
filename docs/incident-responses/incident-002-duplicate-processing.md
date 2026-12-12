# Incident 002: duplicate processing of a P2P transfer

**Source:** PDF Part B3 (p.30), Day 2 (p.47). **Status of the fix:** implemented and tested. Written in the retrospective
style requested by the brief; facts about the legacy FinCore system are taken only from the incident card.

## The incident (from the card)
FinCore posted a P2P transfer twice after a network-timeout retry. The customer was overcharged INR 15,000 and the
case was escalated to the Nodal Officer. Required design response: idempotency-key enforcement and an exactly-once
processing guarantee.

## Root cause (as far as the card shows)
The client could not tell whether its first request succeeded, so it retried; the server had no memory of the first
request and posted it again. This is a protocol gap (no deduplication key), not a database fault.

## Design response (implemented)
| Layer | Mechanism | Evidence |
|---|---|---|
| Ledger | `UNIQUE(idempotency_key)` on `ledger_entries` and on `journal_transactions`; the key is mandatory | migration 005, `001a`; `test_missing_idempotency_key_rejected` |
| API | `idempotency_keys` table, `UNIQUE(user_id, idempotency_key)`, `request_hash` (SHA-256 of endpoint + canonical body), status `PROCESSING/COMPLETED/FAILED`, `expires_at` | migration 008, `transaction_executor.py`, ADR-005 |
| Same key, same body | stored response replayed (HTTP 200, header `Idempotent-Replayed: true`) | `test_duplicate_idempotency_key`, `test_conversion_idempotent`, `test_refund_idempotent_retry` |
| Same key, different body | HTTP 409 `IDEMPOTENCY_CONFLICT` | `test_same_key_different_body_is_409`, `test_same_key_with_different_amount_rejected` |
| Concurrent duplicates | the second request blocks on the unique-index insert and then replays; exactly one posting | `test_concurrent_duplicate_requests_post_exactly_once` |
| Validity | 24 h by default (`NOVAPAY_IDEMPOTENCY_TTL_HOURS`); an expired key is rotated to a new generation | `config.py`, `test_expired_key_creates_new_transaction` |
| Stress | replayed requests were part of the 500/1000-transaction mixed runs without a duplicate posting | `docs/benchmarks/stress_report_stage8.jsonl` (kind `replay`) |

## Acceptance check (PDF Day 2)
"Duplicate idempotency_key INSERT is rejected": covered at API level by the tests above.

## Limitations and open points (stated plainly)
* The brief's A9 describes a background cleanup of stale `PROCESSING` rows every 5 minutes. We do **not** implement that
  job: ADR-005 argues a `PROCESSING` row is never committed and visible, so a crash leaves nothing to clean. This is an
  architectural argument. *(Historical: real process-kill tests were added later in P1 Step 2 Stage 7 and show no committed stale PROCESSING row; see ADR-008 and `docs/crash-recovery-evidence.md`.)*
* After the 24 h window the same client key may post again by design; clients must not rely on the key for longer
  de-duplication.
* A direct SQL test inserting a duplicate `ledger_entries.idempotency_key` was not found in the suite; the constraint
  itself is verified indirectly through the posting tests.
