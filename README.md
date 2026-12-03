# NovaPay Ledger System

A learning project implementing a double-entry ledger with an append-only audit trail.

## Initial stack
- Python 3.11
- FastAPI
- PostgreSQL 16
- SQLAlchemy
- Alembic
- Docker Compose

## Run locally
1. Install Docker Desktop and start it.
2. Open this folder in VS Code.
3. Run:

   ```bash
   docker compose up --build
   ```

4. Open `http://localhost:8000/docs`.
5. Check API health at `http://localhost:8000/api/v1/health`.
6. Check database connectivity at `http://localhost:8000/api/v1/health/database`.

## Important
This is only the project foundation. It is not a production banking system.
Never use real customer funds or real personal/financial data.
Do not commit `.env` or production credentials.

## Planned modules
1. Chart of Accounts and account model
2. Journal and ledger entry model
3. Balanced posting service
4. Idempotency
5. Immutability triggers and hash chain
6. Reversals and refunds
7. Concurrency controls
8. Reporting and audit verification
9. Customer and admin interfaces
