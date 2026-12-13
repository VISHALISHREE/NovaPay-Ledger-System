# NovaPay Ledger System
[![CI](https://github.com/VISHALISHREE/NovaPay-Ledger-System/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/VISHALISHREE/NovaPay-Ledger-System/actions/workflows/ci.yml)

A double-entry accounting ledger for a payments platform: immutable, SHA-256 hash-chained ledger entries,
20 specified transaction types (plus grant, reversal and FX revaluation), multi-currency FX, refunds and
reversals, audit verification, financial reporting, tiered archival (warm partitions, cold CSV/Parquet) and
scheduled operational jobs.

**Educational project - not certified for real funds.** Read [Security limitations and known deviations](#10-security-limitations-and-known-deviations)
and `docs/security.md` before any real deployment.

Specification: `493556C_Ledger_System_Double_Entry_Accounting.pdf` (project code **493556C**).

## Contents
1. [Project overview and objectives](#1-project-overview-and-objectives)
2. [System architecture](#2-system-architecture)
3. [Double-entry accounting workflow](#3-double-entry-accounting-workflow)
4. [Concurrency model](#4-concurrency-model)
5. [API overview](#5-api-overview)
6. [Technology stack](#6-technology-stack)
7. [Docker setup and configuration](#7-docker-setup-and-configuration)
8. [Database migrations](#8-database-migrations)
9. [Testing and coverage](#9-testing-and-coverage)
10. [Security limitations and known deviations](#10-security-limitations-and-known-deviations)
11. [Operations and further documentation](#11-operations-and-further-documentation)

## 1. Project overview and objectives
NovaPay moves money between customer wallets, merchants and system accounts. Every movement is recorded as a
balanced journal of ledger entries; balances, statements and reports are *derived* from the ledger and are never
stored as mutable state.

Objectives (from the specification):
* **Correctness** - every journal balances (debits = credits per currency); money is `Decimal`/`NUMERIC(19,4)`, never float.
* **Immutability and tamper evidence** - entries can never be updated or deleted (database triggers) and form a global SHA-256 hash chain that can be verified end to end.
* **Concurrency safety** - no double spend, no deadlocks, no gaps in the chain position under parallel load.
* **Idempotency and recoverability** - retried requests never post twice; a crash between commit and response is recovered safely.
* **Auditability** - audit verification, anomaly checks, trial balance, reconciliation, period snapshots.
* **Operability** - forward-only checksummed migrations, partition/archive tooling, backups, scheduled jobs, incident post-mortems.

Status of every requirement and deliberate deviation: `docs/compliance-tracker.md`, `docs/submission-notes.md`,
`docs/reviews/final-review.md`.

## 2. System architecture
PostgreSQL 16 is the system of record. A FastAPI service exposes `/api/v1`. Everything financial derives from one
append-only table, `ledger_entries`.

```
client / gateway -> [AuthMiddleware: header | jwt] -> routes -> executor -> handler.build()
                                                                    |              |
                                                       idempotency (ADR-005)   balanced entries
                                                                    |______________|
                                                                           |
                                                                           v
                              ledger_service.post_transaction   (one DB transaction)
                                1. lock accounts (sorted ids + handler extra lock ids)
                                2. lock ledger_chain_state row (FOR UPDATE)   <- single serialisation point
                                3. insert journal + entries; position = last_position + 1;
                                   hash = SHA-256(prev, data)
                                4. handler.finalize (derived rows)
                                5. commit
```

| Layer | Location |
|---|---|
| HTTP routes, auth, middleware | `src/routes/`, `src/middleware/auth.py` |
| Transaction handlers (23: 20 specified + grant, reversal, FX revaluation) | `src/services/transactions/` |
| Posting, hash chain, idempotent executor and crash recovery | `ledger_service.py`, `transaction_executor.py` |
| Audit, anomaly checks (14), trial balance, reports, snapshots | `audit_service.py`, `anomaly_service.py`, `trial_balance_service.py`, `report_service.py`, `snapshot_service.py` |
| FX rates, exposure, report-only revaluation job | `fx_service.py`, `fx_revaluation_report.py` |
| Archival: warm partitions, cold CSV / optional Parquet export, verify, restore | `archive_service.py`, `scripts/archive_partition.py`, `scripts/manage_partitions.py` |
| Scheduler (opt-in jobs, duplicate-guarded, operator retry audit) | `scheduled_jobs.py`, `scripts/scheduler.py` |
| Migrations and seeds | `migrations/` (37 files: 001–036 plus 001a), `seeds/`, `scripts/migrate.py` |

**Data tiers:** hot `ledger_entries` (authority) -> verified monthly-partitioned copy `ledger_entries_archive` ->
cold exports (gzip CSV, optional Parquet). See `docs/architecture/overview.md`, `docs/archival.md`, ADR-003.
Architecture decisions: `docs/architecture/ADR-001` ... `ADR-010`. Schema: `docs/schema/schema.md`, `schema.mmd` and the exported diagram `schema.png` (42 tables, generated from a database with all 37 migration files applied by `scripts/dev/gen_schema_diagram.py`).

## 3. Double-entry accounting workflow
1. A client calls `POST /api/v1/transactions` with a transaction type, amount, currency, accounts and an optional `X-Idempotency-Key`.
2. The executor registers the idempotency key (separate bookkeeping session) and asks the type's handler to **build** a balanced set of entries (debits = credits, per currency).
3. `post_transaction` locks the accounts and the chain row, validates business rules (sufficient funds, limits, status), inserts the journal and its entries with the next chain position and hash, runs the handler's derived-row step and commits atomically.
4. The journal is `POSTED`; the idempotency record is completed. A replay with the same key and body returns the original result (`Idempotent-Replayed: true`); a different body returns 409.
5. Corrections are **new** journals: `POST /transactions/{id}/reversal` posts offsetting entries (at most one reversal per original, enforced by a unique partial index); refunds and chargebacks follow their own guards. Nothing is ever edited.
6. Reports are views over the ledger: trial balance (must net to zero per currency), income statement, balance sheet, account statements/balances, point-in-time snapshots with verification.
7. `GET /audit/verify` recomputes the whole hash chain; `GET /audit/anomalies` runs the 14 integrity checks.

Wallet model, fee recognition and the unrealised-FX account are recorded in ADR-006 and ADR-007; transaction status/lifecycle in ADR-008.

## 4. Concurrency model
Documented and benchmarked in `docs/architecture/ADR-002-concurrency-strategy.md` and `docs/performance.md`.

| Mechanism | Purpose |
|---|---|
| **Pessimistic row locking** - `SELECT ... ORDER BY id FOR UPDATE` on every touched account, ascending ids (`account_service.lock_accounts`) | Serialises writers to the same account: no double spend, no lost update; the fixed order prevents deadlocks |
| **Chain-state locking** - the `ledger_chain_state` row is locked `FOR UPDATE` after the accounts; position = `last_position + 1` (migration 018) | The single serialisation point that keeps the hash chain total-ordered and gapless |
| **Idempotency row lock** - `idempotency_keys` unique row inserted/locked per (user, key) | Concurrent duplicates wait on the first request instead of double posting |
| **Advisory transaction locks** (`pg_advisory_xact_lock`) | Business keys that are not account rows: bill reference, promo code, chargeback original, archive month |
| **Unique constraints as backstop** | `UNIQUE(idempotency_key)`, `UNIQUE(chain_position)`, one posted reversal per original |
| **Admission gate** (`NOVAPAY_MAX_CONCURRENT_TRANSACTIONS`, default 20) | Prevents connection-pool exhaustion (each request uses two connections) |

Lock order is fixed: **accounts (sorted) -> chain row**. Derived tables carry no foreign key to `financial_accounts` (migration 017) because FK checks took
`FOR KEY SHARE` locks that deadlocked with posting. Measured: 50 concurrent withdrawals against a wallet funded for 20 -> exactly 20 succeed, 0 deadlocks.
Throughput is bounded (~20-25 postings/s on the development machine) because every posting serialises on the chain row; the specification's "Speed Demon" target (p99 < 100 ms) is **not met**.

## 5. API overview
Base path `/api/v1`. Machine-readable contract: `docs/api/openapi.yaml` (OpenAPI 3.0.3, 69 paths; Swagger UI rendering verified in Phase 2); live docs at `/docs` in development.
Per-endpoint authorisation policy: `docs/api/endpoint-inventory.md`.

| Group | Endpoints |
|---|---|
| Health | `GET /health`, `GET /health/database`, `GET /` |
| Transactions | `POST /transactions`, `GET /transactions/{journal_id}`, `POST /transactions/{journal_id}/reversal`, `GET /transaction-types` |
| Accounts | `GET /accounts/{id}/balance`, `/statement`, `/statement.csv`, `/balance-history` |
| Trial balance | `GET /trial-balance`, `/trial-balance/reconciliation`, `/trial-balance/reconciliation/runs` |
| Reports | `GET /reports/income-statement`, `/balance-sheet`, `/account-balances`, `/snapshots`, `/snapshots/{id}`, `/snapshots/{id}/verify`, `/currency-exposure` |
| FX | `GET /fx/rates`, `/fx/rates/current`, `/fx/rates/{snapshot_id}`, `/fx/conversions/{journal_id}` |
| Audit (admin) | `GET /audit/verify`, `GET /audit/anomalies`, `GET /audit/export` (tamper-evident period export) |
| Part C controls (admin) | `POST /reports/reconciliation/upi`, `GET/POST /admin/refund-breaker[/reset]`, `GET /admin/liquidity`, `POST /admin/liquidity/check`, `GET /admin/fx-monitor`, `POST /admin/fx-monitor/run`, `POST /confirmations`, `GET /confirmations/{id}`, `POST /confirmations/{id}/reviews` |

The other groups added in Phase 1 (transaction lifecycle, operations, loans, account closure, pending refunds, customers/remittances, settlement) are listed in `docs/api/endpoint-inventory.md`.

Posting requests accept `X-Idempotency-Key` (`:` is not allowed in client keys) and identify the caller with `X-User-Id` (header mode) or a bearer JWT (jwt mode). Errors use stable codes (`TXN_xxxx`).

## 6. Technology stack
Python 3.12 - FastAPI - SQLAlchemy 2 (psycopg 3) - PostgreSQL 16 - Docker / Docker Compose - pytest, pytest-cov - optional `pyarrow` (Parquet cold export, `requirements-parquet.txt`, installed in the Docker image). Rationale: ADR-001.

## 7. Docker setup and configuration
Services in `docker-compose.yml`:

| Service | Purpose |
|---|---|
| `db` | PostgreSQL 16, published on `127.0.0.1:${DB_HOST_PORT:-5434}`, volume `postgres_data`, 256 MB shm |
| `migrate` | one-shot `python scripts/migrate.py up --seed`; the API starts only after it succeeds |
| `api` | FastAPI on `${API_BIND:-127.0.0.1}:${API_HOST_PORT:-8000}`, non-root, healthcheck |
| `scheduler` (profile `scheduler`) | opt-in job runner; nothing is scheduled unless `NOVAPAY_SCHEDULER_JOBS` names a job |
| `tests` (profile `test`) | runs migrations then pytest with coverage against the separate `novapay_test` database |

```bash
cp .env.example .env              # set POSTGRES_PASSWORD to a long random value (never commit .env)
docker compose up --build -d      # db -> migrate (migrations + seeds) -> api
curl http://127.0.0.1:8000/api/v1/health
```
**Never run `docker compose down -v`** - it deletes the ledger volume. **Caution:** `docker compose up` runs the `migrate` service against the main `novapay`
database and applies every pending migration; apply upgrades to an existing database deliberately (`docs/deployment.md`).

Key environment variables (full list in `.env.example` and `docs/security.md`): `POSTGRES_PASSWORD`, `NOVAPAY_ENV`, `NOVAPAY_AUTH_MODE` (`header`|`jwt`), `NOVAPAY_JWT_SECRET/ISSUER/AUDIENCE`,
`NOVAPAY_TRUST_GATEWAY_HEADERS`, `NOVAPAY_CORS_ORIGINS`, `NOVAPAY_ENABLE_DOCS`, `NOVAPAY_MAX_CONCURRENT_TRANSACTIONS`, `NOVAPAY_SCHEDULER_JOBS`, `NOVAPAY_SCHEDULER_POLL_SECONDS`, `NOVAPAY_SCHEDULE_<JOB>_AT`.

Scheduled jobs (UTC, opt-in): `eod_trial_balance` 23:55, `hash_chain_verification` 02:00, `fx_revaluation_report` 23:30 (**report-only**; no automatic FX posting).
`docker compose --profile scheduler up -d scheduler` after setting `NOVAPAY_SCHEDULER_JOBS`. See `docs/deployment.md`.

## 8. Database migrations
Forward-only, ordered, checksummed SQL files in `migrations/` (37 files: numbered `001`–`036`, plus `001a_create_journal_transactions.sql`; the highest number is 036); applied versions and checksums are recorded in `schema_migrations`.
```bash
python scripts/migrate.py status          # applied / pending / checksum drift
python scripts/migrate.py up [--seed]     # apply pending migrations (and idempotent seeds)
```
Inventory with purpose and rollback notes: `docs/migrations.md`; strategy: ADR-004. Migrations 021-026 add the status view, idempotency failure class/retryability,
`job_runs`, `job_run_events` and `journal_transactions.request_hash` (write-once trigger); 027-034 (Phase 1) add UUID v7 defaults, resilience tables, the persisted
lifecycle and `reversals`, **native monthly partitioning of the live ledger (ADR-009)**, account closure, LRS/remittance, merchant settlement and contra account types; 035-036 (Phase 2) add append-only third-party balance confirmations and an online-added nullable `journal_transactions.source_channel`.
Never edit an applied migration; add a new one.

## 9. Testing and coverage
```bash
export COMPOSE_BAKE=false                                   # only if Docker Bake is unavailable
docker compose --profile test build tests
docker compose --profile test run --no-deps --rm tests      # migrations + full suite + coverage against novapay_test
```
Host run (PowerShell): set `DATABASE_URL=postgresql+psycopg://novapay:<password>@127.0.0.1:5434/novapay_test`, then `python -m pytest tests -q` (from the repository root)
(pyarrow-dependent Parquet tests need the Docker image; a handful of tests that need the docker CLI, git or the compose file are skipped on the host).
Tests never touch the main `novapay` database. Stress/load tests are part of the suite; set `NOVAPAY_STRESS_REPORT=<file>` to capture timings.

**Load tests (k6, Part E2):** `tests/load/concurrent-withdrawal.js` (50 concurrent withdrawals: exactly 20 succeed), `concurrent-p2p.js` (20 concurrent transfers, no deadlock) and `migration-during-load.js` (continuous load while a migration is applied; `scripts/load/run-migration-under-k6.sh`). Seed wallets with `scripts/load_seed.py` (refuses the live `novapay` database), run with `docker run grafana/k6`; commands and measured results are in `docs/performance.md` section 3.2.

**Lint and hooks:** `ruff check src tests scripts` (rules in `ruff.toml`), `.pre-commit-config.yaml` (ruff, unit tests, Conventional Commits).

Measured results, command, timestamp, skipped tests and scope of the coverage report: `docs/coverage/README.md` (HTML report `docs/coverage/html/index.html`, data `docs/coverage/coverage.json`).
Real process-kill crash-recovery evidence: `docs/crash-recovery-evidence.md`.

## 10. Security limitations and known deviations
Read in full: `docs/security.md` ("Known limits"), `docs/submission-notes.md`, `docs/reviews/final-review.md`, `docs/compliance-tracker.md`.

Security limitations
* Default auth mode `header` **trusts the caller-supplied `X-User-Id`**; use it only behind an authenticating gateway or locally. `jwt` mode (HS256 only; no JWKS/RS256, login, refresh or revocation) needs an external identity provider; TLS termination is the gateway's job and is not implemented here. HTTP 429 rate limiting exists (Phase 1) but is an in-process, per-worker token bucket, not a distributed limiter.
* No encryption at rest, no secrets manager; credentials come from `.env` (never committed). Identity normalisation (ADR-008 decision 5) is open.

Known deviations / not implemented (honest list)
* Native monthly partitioning of `ledger_entries` is implemented by migration 030 (ADR-009) and was tested in isolation (including a populated-database rehearsal and rollback); **it has not been applied to the main `novapay` database, which is still at migration 020** (applying 021-034 is the owner's decision). Cold storage is local gzip CSV or optional local Parquet: there is **no S3 / Athena**. New rows get UUID v7 (migration 027); historical rows keep their v4 ids because the ids are inside the hash chain. No physical entry-level status column (derived view `ledger_entries_with_status`).
* Phase 1 added the Reversal Summary and external reconciliation reports, a persisted lifecycle and `reversals` table, rate limiting (429), circuit breakers for the payment gateway, bank-transfer API and FX provider, cached-FX fallback, retry queue plus dead-letter queue, quarantine and alerts, and read-only mode (`docs/compliance/phase1-matrix.md`). **The payment gateway, bank-transfer API and FX provider are simulated** behind interfaces (`src/integrations.py`); the breakers and queues are real, but no real external integration exists. The retry queue, stale-key cleanup and nightly jobs run only when the opt-in ops worker / scheduler is started.
* Anomaly detection now has the large-round-amount, after-hours and unusual-account heuristics (review prompts, opt-in). The `scheduler` and `worker` Compose services are opt-in (`--profile scheduler`, `--profile worker`); the scheduler runs the four read-only jobs (EOD trial balance, hash-chain verification, FX revaluation report, FX holding monitor) by default, and the FX revaluation *posting* job only when explicitly enabled.
* Performance: the "Speed Demon" target (p99 < 100 ms at 100 concurrent users) is **not achieved**: measured p99 was 358 ms for 1 user, 837 ms for 8 users and 7,108 ms for 100 users (about 10 postings/s) because every posting serialises on the hash-chain row (`docs/performance.md`). Load tests are pytest/thread based plus k6 scripts in `tests/load/` (run manually; not part of CI).
* Repository layout follows the specification's tree (`src/{config,models,services,middleware,utils,validators,routes}`, `tests/{unit,integration,load}`) **except `src/controllers/`**, which does not exist as a separate package (handlers stay in `src/routes/`). A CI workflow (`.github/workflows/ci.yml`), a pre-commit configuration and contributing notes exist, but **the workflow has never run on GitHub Actions** (no remote); its steps were run locally. Ruff enforces defect rules; the code is not auto-formatted by Black. Earlier commit messages are descriptive, not all Conventional Commits. Day 13: live ledger partitions are never detached (that would break hash-chain verification and historical balances); archive/detach applies to the warm archive only. Deliberate-error lists are in `docs/submission-notes.md` and are not claimed to be exhaustive.
* One historical chain-position gap (26226-26227) is acknowledged append-only with a proven hash link; it is never rewritten.

## 11. Operations and further documentation
| Task | Command / doc |
|---|---|
| Migrate | `python scripts/migrate.py status \| up [--seed]` - `docs/migrations.md` |
| Verify hash chain (read-only) | `python scripts/verify_hashes.py` (exit 0 ok, 1 failed, 2 error) |
| Partitions / archive / cold export (CSV, Parquet) / restore | `docs/archival.md` |
| Backup and recovery | `docs/backup-recovery.md` |
| Rotate the database password | `python scripts/rotate_db_password.py` - `docs/credential-rotation.md` |
| Deploy / upgrade / schedule jobs | `docs/deployment.md` |
| Security model and limits | `docs/security.md` |
| Incidents and post-mortems | `docs/incident-responses/` |
| Performance evidence | `docs/performance.md`, `docs/benchmarks/` |
| Reporting / audit APIs | `docs/reporting.md`, `docs/api/audit-api.md` |
| Submission package | `docs/submission/` (consolidated PDFs), `docs/submission-notes.md` |

Rules this codebase enforces: immutable ledger (DB triggers), no hash rewriting, Decimal for all money, forward-only migrations with
checksums, idempotent requests, separate production and test databases, no credentials in committed files.
