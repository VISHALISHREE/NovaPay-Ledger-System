# Phase 1 self-assessment checklist (Days 1-5, PDF pp.45-50)

Legend: DONE = implemented with evidence; PARTIAL = something exists, gap stated; MISSING = not in the repository.
Written retrospectively, against the repository as it stands; it is not a record of what was reviewed on those days.
Test names refer to `backend/tests/`.

| Day | Deliverable / acceptance item | Status | Evidence / gap |
|---|---|---|---|
| 1 | Mandatory folder structure (`src/{config,models,services,controllers,...}`) | PARTIAL | Layout is `backend/app/{routes,services,models,utils}`, `migrations/`, `seeds/`, `scripts/`, `docs/` (deviation in `docs/submission-notes.md`); no `src/`, no `tests/unit|integration|load` split, no `docs/schema` until this remediation |
| 1 | README, Dockerfile, docker-compose.yml, .env.example | DONE | root `README.md`, `backend/Dockerfile`, `docker-compose.yml`, `.env.example` (placeholders only; `.env` ignored) |
| 1 | PostgreSQL 15+ in Docker | DONE | `postgres:16` |
| 1 | `migrations/001_create_accounts_table.sql` | DONE (renamed) | `001_create_accounts.sql` |
| 1 | `seeds/chart_of_accounts.sql`, minimum 19 accounts | DONE (renamed) | `account_catalog` holds 24 rows in the test DB; seeded by `seeds/financial_accounts.sql` and `reference_data.sql` |
| 1 | `docker compose up` migrates, seeds, starts | DONE | compose `migrate` service runs `migrate.py up --seed`; verified in the final release run; *(historical: the clean-clone run was not yet performed when written; it was done later, 2026-12-11/12 - `docker compose up` from a local clone at `be35092` migrated 27 files, seeded and started healthy; see `docs/coverage/README.md`)* |
| 1 | ADR-001 | DONE | `docs/architecture/ADR-001-technology-stack.md` (added in remediation) |
| 2 | `ledger_entries` with Part A2.3 columns | PARTIAL | all columns except entry-level `status` (it lives on `journal_transactions`; deviation noted) |
| 2 | SHA-256 hash chain | DONE | `utils/hash_chain.py`; `test_hash_chain.py` (4 tests), `test_audit_stage6.py` |
| 2 | CHECK(amount>0), NOT NULL audit fields, UNIQUE(idempotency_key) | DONE | migration 002 / 005; `test_negative_amount`, `test_duplicate_idempotency_key` |
| 2 | BEFORE UPDATE/DELETE immutability triggers | DONE | migration 003; presence asserted in `test_migrations_stage8.py`; UPDATE and DELETE on hot `ledger_entries` are executed and rejected, with the row proven unchanged, in `test_ledger_immutability_p1.py` (added after this checklist was first written; the triggers are checked to be enabled). TRUNCATE is deliberately not attempted. *Historical status when this checklist was written: PARTIAL, no such test existed.* |
| 2 | `migrations/003_create_immutability_triggers.sql`, `src/utils/hash.js` equivalent | DONE | `003_create_immutability_triggers.sql`, `utils/hash_chain.py` |
| 2 | incident-002 post-mortem | DONE | `docs/incident-responses/incident-002-duplicate-processing.md` (added in remediation) |
| 3 | Journal service, balance validation, atomic persist | DONE | `ledger_service.post_transaction`; `test_balanced_transaction`, `test_unbalanced_transaction`, `test_single_entry_rejected` |
| 3 | Types 1-4 (deposit, withdrawal, P2P, fee) | DONE | `transactions/deposit.py`, `withdrawal.py`, `p2p.py`, `bill.py`/fee handlers; `test_transaction_types.py`, `test_api_transactions.py` |
| 3 | Unbalanced entry returns HTTP 422 | DONE | API validation/error handlers (`errors.py`, `main.py`) |
| 3 | Request schema validators | DONE | Pydantic payloads in `transactions/base.py` and per handler |
| 4 | Corrected trial-balance query, `GET /api/v1/trial-balance` with date filter | DONE | `trial_balance_service.py`; `test_as_of_date_filters_history` |
| 4 | Balance derivation and snapshot cache | DONE | `balance_service.py`, migration 009 (named `009_create_balance_snapshots.sql`, not 004) |
| 4 | 100+ random transactions keep debits = credits | DONE | `test_trial_balance_after_150_random_transactions` |
| 4 | incident-004 post-mortem | DONE | added in remediation |
| 5 | Types 5-8 (QR/online merchant, bill, interest accrual) | DONE | `merchant.py`, `bill.py`, `interest.py`; `test_transaction_types.py` |
| 5 | OpenAPI 3.0 spec `docs/api/openapi.yaml` | DONE | added in remediation, converted from FastAPI's 3.1 output; passes `openapi-spec-validator` 0.9.0; Swagger UI rendering was checked in Phase 2: rendered with `swagger-ui-dist` in headless Edge, 72 operations, 0 errors (see `docs/api/openapi-notes.md`) |
| 5 | Request/response audit logging middleware | PARTIAL | `audit_log.py` logs JSON per request (id, route, status, duration, actor); no request/response bodies by design (`test_middleware_excludes_sensitive_data`). Its `actor` is the raw `X-User-Id` header (see submission-notes F1). Transaction-level fields are emitted separately by `transaction_executor._log` as a structured `transaction` event (transaction id, type, status, user id, idempotency key, account ids, duration, error); *corrected in P1 Step 2 Stage 1, the earlier text said there were none* |
| 5 | 200+ random transactions across 8 types keep the trial balance balanced | PARTIAL | covered by the 150-transaction test and the 500/1000 mixed runs; no run restricted to exactly types 1-8 |
| 5 | This checklist | DONE | this file |

## Summary
Phase 1 core (schema, hash chain, posting engine, types 1-8, trial balance) is implemented and tested. Open items carried into
later phases: native partitioning is a later-phase item (ADR-003) *(since implemented by migration 030 / ADR-009 in the 2026-12-12 Phase 1 work and tested in isolation; not applied to the main database)*, the immutability-trigger behaviour test (*since added: `test_ledger_immutability_p1.py`*), and the lifecycle-state
model (INITIATED/PROCESSING/...) that the PDF describes (*partly addressed later: ADR-008; INITIATED remains unpersisted*).
