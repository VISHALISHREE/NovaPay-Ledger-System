# Incident 012: 340 ledger entries without creator metadata

**Source:** PDF Part B3 (p.30), Day 12 (p.54). **Status:** database constraint and application check implemented; tested (`test_created_by_p1.py`; an earlier test gap was closed).

## The incident (from the card)
A compliance audit found 340 entries without creator metadata; initiators could not be traced. Required response:
NOT NULL on `created_by` plus application-level enforcement.

## Design response (implemented)
* `ledger_entries.created_by VARCHAR(100) NOT NULL` (migration 002), `posted_at`, `effective_date`, `created_at` also NOT NULL.
* `ledger_service.post_transaction` rejects an empty or over-long `created_by` before any write
  ("A valid created_by value is required."), and rejects an existing idempotency key reused by a different creator.
* The actor is taken from authentication. In JWT mode identity comes only from the verified token; the client-supplied
  `X-User-Id` is discarded (`app/auth.py`, tests in `test_authorization_release.py`). Admin/system actors are prefixed
  `ADMIN:`/`SYSTEM:`.
* The immutability triggers make a creator value unchangeable once written.
* Every request is logged as a structured JSON record with a request id; the id is stored on
  `journal_transactions.request_id` (migration 015), giving a second trace from entry to request.

## Evidence
`migrations/002_create_ledger_entries.sql` (NOT NULL), `backend/app/services/ledger_service.py` (validation),
`test_authorization_release.py` (identity handling), `test_audit_stage6.py` (middleware logging tests).

## Honest gaps
* *(Historical: when first written, no dedicated test existed.)* `backend/tests/test_created_by_p1.py` now proves that a missing, empty, whitespace-only or over-long `created_by` is rejected with nothing written, and that a direct INSERT with NULL is rejected by the database on both `ledger_entries` and `journal_transactions`.
* In the structured request log the `actor` field is read from the raw `X-User-Id` header, not from the verified token
  identity (`audit_log.py`), so in JWT mode it can differ from `created_by`.
