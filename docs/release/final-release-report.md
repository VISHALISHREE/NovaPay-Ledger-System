# NovaPay Ledger System - final release verification report

Date of verification: 2026-12-05. Scope: verification only, no features added. Every "evidence" below was produced by a
command run during this verification (or is labelled as carried over from an earlier stage run). Nothing here claims
production readiness: see sections 6 and 7.

## 1. Test and coverage report
| Item | Result |
|---|---|
| Command | `docker compose --profile test run --rm --no-deps tests sh -c "python scripts/migrate.py up --seed && python -m pytest tests -q -rs --cov=app --cov-report=term-missing"` |
| Outcome | **351 passed, 1 skipped, 0 failed**, exit 0, 352.9 s |
| Coverage | **96%** (3,175 statements, 122 missed). Lowest: `refund_service` 79%, `ledger_service` 89%, `routes/transactions` 90%, `fx_service` 90% |
| Skipped test | `test_migrations_stage8.py::test_clean_database_builds_from_migrations_and_is_idempotent` - needs the docker CLI, absent inside the test container **by design**. Run on the host the same day: `test_migrations_stage8.py` **13 passed, 0 skipped** (it starts a throw-away postgres, applies all migrations, re-runs, checks triggers/identity) |
| Earlier run | the previous full run showed 2 skips. That log was captured without skip reasons, so which second test skipped cannot be proven. Two Stage 7 tests have state-dependent guard skips (no snapshot yet / EUR not configured); neither skipped in this run |
| Suite on a migration-built clean DB | 336 passed (one real-data test deselected) earlier in this stage |
| Coverage caveat | measured in Docker only (host pip has an SSL problem) |

Test files: 20 (`backend/tests/`), including 30 archival, 28 security, 6 stress scenarios, gapless-chain, statement-paging and migration tests. Mutation checks were run for archive verification, gap acknowledgement, chain allocation and statement paging (each mutation was caught).

## 2. Database integrity (final state of `novapay_test`, read-only, application services)
| Check | Result |
|---|---|
| Hash chain | VERIFIED, 59,815/59,815 entries, 0 failed, 2.6 s; formats: 59,795 canonical + 20 legacy-scale-2 |
| Acknowledged gap | exactly one: 26226-26227, by `ADMIN-stage8`, evidence `hash_link_intact: true`; reported under `acknowledged_gaps`, link across it verified |
| Chain head | `ledger_chain_state.last_position` 59,817 = max entry position; `last_hash` equals the head entry's hash |
| Trial balance | balanced; difference 0.0000 in INR, USD, EUR |
| Balance sheet | balanced |
| Reconciliation | OK, 0 mismatches |
| Anomaly detection | CLEAN, 14 checks, 0 findings |
| Snapshots | 119 of 119 CONSISTENT |
| Negative customer wallets | 0 |
| CLI | `scripts/verify_hashes.py` exit 0 on `novapay_test` and on `novapay` |
No ledger row or hash was modified. **Caveat:** the main `novapay` database holds 0 ledger entries, so its integrity result is vacuous; all real data and stress evidence live in `novapay_test`.

## 3. Migration verification
* 21 files (`001`..`020` plus `001a`) on disk; all 21 tracked in **both** `novapay` and `novapay_test`; stored checksums equal the files' SHA-256 and each other; no extra tracked files.
* Second `migrate.py up` on both databases: no `APPLYING` lines, exit 0.
* Clean build: host test above (container build, rerun idempotent). Earlier: schema of a clean build identical to `novapay_test` over 1,363 objects (columns, indexes, triggers, constraints) after 019.
* **019 - the "online" claim:** it is *not* online and no longer claims to be. It runs transactionally (NOT VALID then VALIDATE in one transaction = brief exclusive lock proportional to `journal_transactions`). The enforced guarantee is for migrations that *do* need online execution: the runner rejects a misplaced `no-transaction` marker and a test requires the marker on any `CONCURRENTLY` DDL.
* **020:** applied in both databases; index valid and ready; no invalid indexes in either; applied under load in the benchmark with 0 errors (section 8).
* **Checksum modification:** one deliberate UPDATE of 019's stored checksum in `novapay_test` (file corrected before it was ever committed or applied to `novapay`). Disclosed in `docs/migrations.md`. History is consistent across both databases; git has no migration with more than one commit.
* `006` is *baselined* in `novapay_test` but executed in `novapay`; the index exists in both.

## 4. Backup and recovery (details in `docs/backup-recovery.md`)
Dump TOC valid; a corrupted dump is rejected; good dump restored into a fresh container: entry count, max position, chain head hash, journal/snapshot/migration counts all identical to source; `verify_hashes.py` VERIFIED 59,815, 0 failed; immutability trigger still blocks DELETE after restore; no existing database touched (restore target was a disposable container). **Limits:** no WAL/PITR; no production-scale timing (5-6 s at 15 MB); no off-site/encrypted storage; the documented in-server `createdb` path was not run literally.

## 5. Deployment verification (running compose stack)
| Item | Evidence |
|---|---|
| API health | container `healthy`; `/api/v1/health` -> status ok, DB up, partitions OK (36), 21 migrations |
| Non-root | `id` in container: uid 10001 (`novapay`) |
| Network binding | `127.0.0.1:5434` and `127.0.0.1:8000` only (netstat); connecting via the host's LAN IP is refused for both |
| Production validation | `NOVAPAY_ENV=production` with header mode -> exit 1 (refuses); jwt with short secret -> exit 1; valid >=32-byte secret -> starts |
| Secrets | no `.env`, dump, key or the dev password in the tracked tree; `.env` git-ignored; `docker inspect` of the api container shows `DATABASE_URL` (which embeds the DB password) and `NOVAPAY_JWT_SECRET` in its environment (normal for compose; use a secret manager in production); no secret in image history. **Exception: see K2 (git history)** |
| Config as deployed | `NOVAPAY_ENV=development`, `AUTH_MODE=header` (the compose defaults). `restart` policy is `no` |

## 6. Remaining production dependencies (not implemented here)
External identity provider and key management; TLS termination; rate limiting/WAF; WAL archiving + PITR and off-site backups; authorisation on the open read endpoints (K1) or a gateway that enforces it; multi-instance load testing and connection-pool sizing; secret management and password rotation; monitoring/alerting and scheduled jobs (partition creation, archive, daily verification) - documented in `docs/deployment.md` but not scheduled by the repo.

## 7. Known issues
| # | Issue | Severity |
|---|---|---|
| K1 | **Unauthenticated/unauthorised read endpoints** (verified live, 200 with no header): trial-balance, reconciliation (also writes a status row), `GET /transactions/{id}`, `GET /accounts/{id}/balance`, currency-exposure, FX reads, transaction-types, health/database | **High** - blocks any non-trusted-network exposure |
| K2 | Early git history (`e566ebb`, removed in `e525eb0`) contains the default dev DB password `REDACTED_DEV_PASSWORD`, and the live compose database still uses it. No git remote exists, so nothing was pushed. History not rewritten (your decision) | Medium - rotate before any push/deploy |
| K3 | Header-mode default (`X-User-Id` trusted) in compose; JWT mode is HS256-only with a shared secret, no revocation | Medium |
| K4 | Throughput bounded by one chain lock: ~23 postings/s measured | Design limit |
| K5 | One historical chain-position gap acknowledged in `novapay_test` (cause fixed by migration 018) | Low, disclosed |
| K6 | Scratch databases left for you to drop manually: `novapay_clean_check`, `novapay_clean_check2`; `novapay_test` keeps growing (immutable data) | Housekeeping |
| K7 | Reporting cost grows with data: balance sheet ~308 ms and hot-account statement ~141 ms at 500k synthetic entries; whole-range totals are O(entries) | Low |
| K8 | Spec PDF was not re-audited line by line in this verification; compliance rests on the earlier stage reviews and tests | Process gap |
| K9 | Archive partitions pre-created to Dec 2027; `manage_partitions.py create` must be scheduled; health reports missing partitions | Operational |
| K10 | Compose probe of the reconciliation GET wrote one `system_checks` row to `novapay` (non-ledger) | Trivial, disclosed |

## 8. Performance summary (full detail: `docs/performance.md`, raw data `docs/benchmarks/`)
1000 randomised transactions: 990 posted, 10 business-rule rejections, 0 server errors, 43.4 s, p95 911 ms (carried over from the Stage 8 run, same code except docs/tests since). 50 concurrent withdrawals: exactly 20 succeeded. Statement page 1 on a 250k-entry account: 315 -> 141 ms; concurrent index build under 6-thread load: 0 errors in all phases. Synthetic, single machine, single run: relative evidence, not capacity.

## 9. Release checklist

### COMPLETED (with evidence)
* Full Docker test suite: 351 passed / 1 explained skip / 0 failed, coverage 96% (section 1)
* Hash chain, chain head, trial balance, balance sheet, reconciliation, anomalies, 119 snapshots on final data (section 2)
* Immutability triggers, gapless allocation, acknowledged-gap handling (sections 2, tests)
* Migration tracking, checksums, idempotent re-run, clean-container build, 020 index (section 3)
* Backup integrity check, corruption rejection, restore equality and post-restore verification (section 4)
* Docker deployment: healthy, non-root, loopback-only, production config refusal (section 5)
* Stress tests incl. 1000 randomised transactions, concurrent withdrawals/P2P/refund-reversal/snapshots (carried over from the Stage 8 run, `docs/benchmarks/stress_report_stage8.jsonl`; re-executed inside the 351-test Docker run today)
* Archival tiers with verification and cold export/restore (30 tests); partition management
* Documentation set (docs/ index below)

### PARTIALLY COMPLETED
* Authorisation: admin/owner checks on audit, reports, snapshots, statements; **none on 9 read endpoints (K1)**
* Authentication: JWT HS256 mode implemented and tested; production IdP integration not done
* Backup/recovery: logical dump/restore proven; no PITR, off-site, or production-size timing
* Zero-downtime: shown for one concurrent index under light load only
* Spec conformance: tested extensively, not re-audited against the PDF in this pass (K8)
* Performance: measured at 500k synthetic entries on one machine; no multi-instance data

### NOT IMPLEMENTED
* Authorisation on the open read endpoints; rate limiting; TLS; token revocation; RS256/JWKS
* WAL archiving / PITR; automated scheduling of partition/archive/verification jobs
* Physical purge of >10-year data (report-only by design)
* Rotation of the dev database password / history clean-up

### NEEDS EXTERNAL CONFIGURATION
* Identity provider + gateway (TLS, rate limiting, header stripping); secret manager; production `NOVAPAY_*` settings
* Backup storage, PITR, monitoring/alerting, job scheduler
* Production-sized hardware, pool sizing, multi-instance load test

## 10. Documentation index
`README.md` (setup) - `docs/architecture/overview.md` + ADR-003/005/006/007 - `docs/api/endpoint-inventory.md`, `audit-api.md`, `reporting.md` -
`docs/migrations.md` (inventory + rollback + incident) - `docs/performance.md` - `docs/security.md` - `docs/backup-recovery.md` -
`docs/archival.md` - `docs/deployment.md` - `docs/incident-responses/` - this report.
