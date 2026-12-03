# Architecture Notes — Initial Decisions

- PostgreSQL is the system of record.
- FastAPI exposes versioned REST endpoints under `/api/v1`.
- Financial amounts will use PostgreSQL `NUMERIC`, never floating-point types.
- Posted ledger entries will be append-only; corrections use new reversal entries.
- Every journal must balance: total debits equal total credits, per currency.
- All journal lines for one transaction must commit or roll back atomically.
- Idempotency and concurrency controls will be implemented before expanding transaction types.

These are initial project decisions and will be refined as the requirements are implemented.
