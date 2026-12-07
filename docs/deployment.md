# Deployment guide

## Prerequisites
Docker Desktop / Engine with Compose v2. A `.env` file (copy `.env.example`; never commit it) with at least
`POSTGRES_PASSWORD`.

## First start
```
cp .env.example .env            # then edit POSTGRES_PASSWORD (long, random)
docker compose up --build -d    # db -> migrate (up --seed) -> api
docker compose ps               # api should become "healthy"
curl http://127.0.0.1:8000/api/v1/health
```
Order is enforced: the `migrate` service must exit successfully before `api` starts. Migrations are
ordered, checksummed and idempotent (`docs/migrations.md`).

## Upgrades
1. Back up (`docs/backup-recovery.md`) and confirm the backup restores.
2. `git pull`, `docker compose build api`.
3. `docker compose run --rm --no-deps migrate` (or `python scripts/migrate.py status` then `up`).
   Review `rollback-info` for anything new. Online-safe files are marked in their headers.
4. `docker compose up -d api` (recreates only the API container).
5. Verify: `/api/v1/health`, `python scripts/verify_hashes.py`, trial balance, reconciliation.

**Never** `docker compose down -v` (deletes the ledger volume), never drop/reset a database to "start clean".

## Production configuration
Set (see `docs/security.md`): `NOVAPAY_ENV=production`, `NOVAPAY_AUTH_MODE=jwt` with a >=32-byte
`NOVAPAY_JWT_SECRET` from a secret manager, `NOVAPAY_JWT_ISSUER`/`AUDIENCE`, explicit
`NOVAPAY_CORS_ORIGINS`, docs off. The process refuses to start on an unsafe combination. Terminate TLS at a
gateway; keep the DB off public networks; keep `API_BIND` on loopback or a private interface.

## Scheduled jobs (not run by this repo - schedule them in your platform)
| Job | Command | Cadence |
|---|---|---|
| Partition creation | `python scripts/manage_partitions.py create --months-ahead 6` | monthly |
| Archive newly eligible month | `python scripts/archive_partition.py archive YYYY-MM` | monthly |
| Chain verification | `python scripts/verify_hashes.py` (exit 0/1/2) | daily |
| Backup + restore drill | `docs/backup-recovery.md` | daily / weekly |

### Built-in scheduler (opt-in, P1 Step 2 Stage 4)
`docker compose --profile scheduler up -d scheduler` runs `scripts/scheduler.py run` (UTC). It does nothing unless `NOVAPAY_SCHEDULER_JOBS` names registered
jobs. Registered (all read-only, UTC): `eod_trial_balance` 23:55, `hash_chain_verification` 02:00 and `fx_revaluation_report` 23:30; enable with e.g. `NOVAPAY_SCHEDULER_JOBS=eod_trial_balance,hash_chain_verification,fx_revaluation_report` and move a slot with `NOVAPAY_SCHEDULE_<JOB>_AT=HH:MM` (compose passes `NOVAPAY_SCHEDULE_FX_REVALUATION_REPORT_AT` too). `fx_revaluation_report` is **REPORT-ONLY**: it reports exposure, rate health and the unrealised result that revaluation *would* book, and **posts nothing**; it is not accounting revaluation, which stays a separate privileged API transaction that is never scheduled. A missing, stale or expired rate makes the report `complete=false` (`system_checks` status `WARNING`, log `fx_report_incomplete`) rather than failing the run; no rate is invented. Inspect with `python scripts/scheduler.py jobs|status`; run one by hand with `once JOB --date YYYY-MM-DD` (still duplicate-guarded). Missed dates are never back-filled automatically. A failed run shows in `job_runs`, `scheduler:<job>` on `system_checks` and the `job_failed` log event; there is no external alert channel. **An unbalanced trial balance or a hash-chain finding is terminal: it is not retried automatically.** `python scripts/scheduler.py status` marks it `OPERATOR ACTION REQUIRED`; after investigating, rerun with `python scripts/scheduler.py retry JOB --date YYYY-MM-DD --operator NAME --reason TEXT` (optional; each retry is recorded durably, with operator, attempt, reason and the replaced failure, in the append-only `job_run_events` table, and shown with `python scripts/scheduler.py history JOB [--date YYYY-MM-DD]`). Only infrastructure failures (database connection/interface errors, `ConnectionError`, `TimeoutError`, lock contention) retry automatically with backoff; **any other, unexpected exception is terminal and also needs an operator retry**. The compose `scheduler` service passes `NOVAPAY_SCHEDULE_EOD_TRIAL_BALANCE_AT` and `NOVAPAY_SCHEDULE_HASH_CHAIN_VERIFICATION_AT` through; unset or empty means the default (23:55 and 02:00 UTC).
Migrations 021-024 must be applied to the target database first; they have **not** been applied to the main `novapay` database.

## Operations
* Connection pooling is SQLAlchemy's (`app/database.py`); concurrent posting is bounded by
  `NOVAPAY_MAX_CONCURRENT_TRANSACTIONS`. Posting is serialised on one chain row by design (see
  `docs/performance.md` for measured throughput) - scale reads, not writers.
* Logs: request id on every response (`X-Request-ID`) and stored on `journal_transactions.request_id`.
* Incidents: `docs/incident-responses/`.
