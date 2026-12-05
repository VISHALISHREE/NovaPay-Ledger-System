# NovaPay Ledger System

A double-entry accounting ledger: immutable, SHA-256 hash-chained entries, 20 transaction types, FX,
refunds/reversals, audit verification, reporting, archival. **Educational project - not certified for
real funds.** See `docs/security.md` ("Known limits") before any real deployment.

Stack: Python 3.12, FastAPI, SQLAlchemy 2, PostgreSQL 16, Docker Compose, pytest.

## Quick start (Docker)
```bash
cp .env.example .env            # set POSTGRES_PASSWORD to a long random value (never commit .env)
docker compose up --build -d    # db -> migrations + seeds -> api
curl http://127.0.0.1:8000/api/v1/health
```
API docs (development only): http://127.0.0.1:8000/docs . The database is published on 127.0.0.1:5434
(`DB_HOST_PORT` to change). **Never run `docker compose down -v`** - it deletes the ledger volume.

## Tests
```bash
docker compose --profile test run --rm --no-deps --build tests     # full suite with coverage
```
Host run (PowerShell): `$env:DATABASE_URL="postgresql+psycopg://novapay:<password>@127.0.0.1:5434/novapay_test"`
then `cd backend; python -m pytest tests -q`. Tests use `novapay_test`; the main `novapay` database is separate.
Stress tests (`tests/test_stress_stage8.py`) are part of the suite; set `NOVAPAY_STRESS_REPORT=<file>` to
capture timings as JSON lines.

## Operations
| Task | Command / doc |
|---|---|
| Migrate | `python scripts/migrate.py status \| up [--seed]` - `docs/migrations.md` |
| Verify hash chain (read-only) | `python scripts/verify_hashes.py` (exit 0 ok, 1 failed, 2 error) |
| Partitions / archive / cold export / restore | `docs/archival.md` |
| Backup and recovery | `docs/backup-recovery.md` |
| Rotate the database password | `python scripts/rotate_db_password.py` - `docs/credential-rotation.md` |
| Endpoint authorisation policy | `docs/api/endpoint-inventory.md` |
| Deploy / upgrade / schedule jobs | `docs/deployment.md` |
| Security model and limits | `docs/security.md` |
| Incidents | `docs/incident-responses/` |
| Performance evidence | `docs/performance.md` |
| Architecture decisions | `docs/architecture/` (ADR-003 retention, 005 idempotency, 006 wallets, 007 FX) |
| Reporting / audit APIs | `docs/reporting.md`, `docs/api/audit-api.md` |

## Rules this codebase enforces
Immutable ledger (DB triggers), no hash rewriting, Decimal for all money, forward-only migrations with
checksums, idempotent requests, separate production and test databases, no credentials in committed files.
