# Audit architecture (Stage 6)

## Components

| Component | File | Role |
|-----------|------|------|
| Chain verifier | `src/services/audit_service.py` | `check_chain_entries` (pure), `verify_chain` (streaming, date-aware), `verify_ledger_integrity` (original, kept) |
| Anomaly detector | `src/services/anomaly_service.py` | Deterministic SQL checks, read-only |
| Audit API | `src/routes/audit.py` | `GET /api/v1/audit/verify`, `GET /api/v1/audit/anomalies` (admin only) |
| Activity log | `src/middleware/audit_log.py` | One structured JSON line per request on logger `novapay.audit` |
| CLI | `scripts/verify_hashes.py` | Read-only verification, exit codes 0/1/2 |

## Hash chain recap

Every `ledger_entries` row stores `previous_hash` and `hash` (SHA-256 over the
canonical entry fields + the previous hash) and a global, gapless
`chain_position`. `ledger_chain_state` (id = 1) holds the last position/hash.
Historical rows use either the canonical four-decimal format or one of the
legacy Decimal scales 0-4; the verifier accepts all of them and **never
recomputes or rewrites a stored hash** - the chain always continues from the
stored value.

## What `verify` checks

For every entry in scope: position = previous + 1; `previous_hash` equals the
previous entry's stored hash; the stored hash reproduces from the entry's
fields. Then, always: `ledger_chain_state` position and hash equal the
table-wide tail entry.

## How date-bounded verification works

`created_at` is **not** monotonic with `chain_position` (measured on the real
ledger), so filtering rows by date and assuming a contiguous run would be wrong.
Instead:

1. `start_date`/`end_date` select matching entries by `created_at`.
2. Their `MIN`/`MAX` chain position define a span; the **whole contiguous span**
   is verified (entries inside the span but outside the date range are verified
   too - conservative, never skipped).
3. The entry at `span.from - 1` is the **anchor**. Its stored hash is the
   expected `previous_hash` of the first entry, so a slice is proven to link to
   the rest of the chain. A missing anchor is reported (`MISSING_ANCHOR_ENTRY`).
4. The anchor's own content is verified by whichever run contains it; a slice
   run vouches for its span plus the link, not for entries outside it.
5. The chain-state comparison with the table tail runs regardless of range.

A date filter is a convenience for large ledgers. **A full verification is the
authoritative integrity check.** The `created_at` column is not part of the
hash, but UPDATE/DELETE on `ledger_entries` are blocked by triggers.

Response: exact `failed_positions`, `first_failed_position`, per-error
`type`/`chain_position`/`message`, and the verified span and anchor.
Error types: `INVALID_CHAIN_POSITION`, `BROKEN_HASH_LINK`, `HASH_MISMATCH`,
`CHAIN_POSITION_MISMATCH`, `CHAIN_HEAD_MISMATCH`, `MISSING_CHAIN_STATE`,
`MISSING_ANCHOR_ENTRY`.

A single altered entry yields a `HASH_MISMATCH` at that position and a
`BROKEN_HASH_LINK` at the next one (because the chain continues from the stored
hash); a deleted entry yields `INVALID_CHAIN_POSITION` + `BROKEN_HASH_LINK` at
the following position.

## Anomaly checks (all deterministic)

CRITICAL: `UNBALANCED_JOURNAL`, `DUPLICATE_LEDGER_IDEMPOTENCY_KEY`,
`DUPLICATE_JOURNAL_IDEMPOTENCY_KEY`, `INVALID_ACCOUNT_REFERENCE`,
`ACCOUNT_CURRENCY_MISMATCH`, `ORPHAN_LEDGER_ENTRY`,
`POSTED_JOURNAL_WITHOUT_ENTRIES`, `ENTRIES_ON_UNPOSTED_JOURNAL`,
`REVERSAL_ORIGINAL_MISSING`, `REVERSAL_OF_REVERSAL`, `MULTIPLE_POSTED_REVERSALS`,
`REVERSAL_AMOUNT_MISMATCH`, `HASH_CHAIN_INTEGRITY` (from the verifier).
WARNING: `POSTED_JOURNAL_WITHOUT_POSTED_AT`.
INFO (opt-in `include_heuristics=true`): `LARGE_ROUND_AMOUNT` (configurable via
`NOVAPAY_AUDIT_ROUND_AMOUNT_MIN/UNIT`), `AFTER_HOURS_ENTRY` (customer-initiated journals posted outside
`NOVAPAY_BUSINESS_HOURS_START/END` in `NOVAPAY_BUSINESS_TZ`; `SYSTEM*` actors excluded) and `UNUSUAL_ACCOUNT_ACTIVITY` (an entry on a customer
account quiet for more than `NOVAPAY_UNUSUAL_ACCOUNT_QUIET_DAYS`). All are review prompts, not evidence of fraud.

Several checks guard conditions the schema already forbids (foreign keys,
unique keys, the one-reversal index). They stay because they prove the
constraints are intact. Not implemented because the schema cannot support them
reliably: orphaned idempotency records (a foreign key makes them impossible)
and suspicious-velocity patterns (would be statistical guesses).

## Activity log

One JSON line per request: `event, timestamp, request_id, method, route
(template), status, duration_ms, actor`. See `docs/security.md` for what is
deliberately not recorded. Logging failures are swallowed and cannot affect a
response or a transaction. The log is operational (stdout/log shipper), not a
tamper-evident store; the ledger chain is the tamper-evident record.
