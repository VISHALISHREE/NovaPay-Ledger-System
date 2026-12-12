# NovaPay Ledger System - final release verification report

> **Historical document (2026-12-05/06).** All test counts and coverage figures in this report (351 passed / 387 passed, 96%) are results *of that date* and are kept unchanged as evidence. They are **not** the current numbers. Current status (2026-12-11, code at `c9f9888` plus the documentation commit): last verified full Docker suite 780 passed, 8 skipped, 0 failed; freshly measured coverage in `docs/coverage/README.md`; migrations: 27 files, numbered 001–026 plus 001a (021-026 applied to `novapay_test` only, main `novapay` at 020). Phase 1 (2026-12-12, uncommitted): 886 passed, 0 failed, 8 skipped, 95% coverage, 35 migration files (001–034 plus 001a), hash chain VERIFIED over 22,227 entries (`docs/coverage/README.md`, `docs/compliance/phase1-matrix.md`); the figures in this report remain historical. Later stages (scheduler, FX report job, real crash-recovery tests, Parquet export) are described in `docs/submission-notes.md` section H and `docs/reviews/final-review.md` section 5.

> ## Addendum 2026-12-05/06: release blockers K1 and K2 remediated
> | Blocker | Result | Evidence |
> |---|---|---|
> | K1 authorisation | **Fixed** - policy per endpoint in `docs/api/endpoint-inventory.md` | 34 new tests (`test_authorization_release.py`), 5 mutation checks caught; live HTTP matrix on the deployed container; live JWT server run (24 requests, spoofed header ineffective, cross-customer 403/404, 0 server errors) |
> | K1b read-only GET | **Fixed** - `GET /trial-balance/reconciliation` is read-only; recording moved to admin `POST /trial-balance/reconciliation/runs` | all-table row-count test across repeated GETs; mutation that restores the old behaviour is caught |
> | K2 password rotation | **Done** - `scripts/rotate_db_password.py`; old default rejected, new works on `novapay` and `novapay_test`, API recreated healthy | data fingerprints identical before/after (entries, max position, chain head, journals, accounts, migrations); SCRAM verifier validated against a real PostgreSQL; plaintext never printed or sent to the server |
> | K2 history cleanup | **Done** - history rewritten from a verified backup | 0 of 14 revisions, 0 commit messages and 0 of 382 objects contain the old password; old vs new trees identical except 3 substituted files; HEAD tree hash unchanged; `git fsck` clean (`docs/release/git-history-cleanup.md`) |
>
> Final verification after the fix (rewritten repository, rotated credential): Docker suite **387 passed, 6 skipped (container-environment only), 0 failed, coverage 96%** (3,208 statements, 121 missed); the same 6 skipped tests run on the host: with the authorization, credential, migration and JWT-security files, **82 passed, 0 skipped**; ledger integrity on `novapay_test` (79,050 entries): chain VERIFIED, one acknowledged gap, chain head matches, trial balance and balance sheet balanced, reconciliation OK, anomalies CLEAN, 152/152 snapshots CONSISTENT; `verify_hashes.py` exit 0 on both databases.
> Existing-test changes caused by the new policy: 26 call sites now send an admin header (assertions unchanged) and one JWT assertion became stricter (`403` instead of `(200, 404)`).
> Still **not production-ready**: see "Remaining production dependencies" - identity provider, TLS, rate limiting, WAL/PITR, multi-instance testing, least-privilege DB role remain open. Sections below are the original report; K1 and K2 rows are superseded by this addendum.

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
External identity provider and key management; TLS termination; rate limiting/WAF; WAL archiving + PITR and off-site backups; a least-privilege database role; an identity provider whose `sub` equals the account owner reference; multi-instance load testing and connection-pool sizing; secret management and password rotation; monitoring/alerting and scheduled jobs (partition creation, archive, daily verification) - documented in `docs/deployment.md` but not scheduled by the repo.

## 7. Known issues
| # | Issue | Severity |
|---|---|---|
| K1 | ~~**Unauthenticated/unauthorised read endpoints** (verified live, 200 with no header): trial-balance, reconciliation (also writes a status row), `GET /transactions/{id}`, `GET /accounts/{id}/balance`, currency-exposure, FX reads, transaction-types, health/database~~ **FIXED (see addendum)** | was High |
| K2 | ~~Early git history (initial commit; removed from code in the next commit) contained the project's default development DB password, and the live compose database still uses it. No git remote exists, so nothing was pushed. History not rewritten (your decision)~~ **FIXED: password rotated, history cleaned (see addendum)** | was Medium |
| K3 | Header-mode default (`X-User-Id` trusted) in compose; JWT mode is HS256-only with a shared secret, no revocation | Medium |
| K4 | Throughput bounded by one chain lock: ~23 postings/s measured | Design limit |
| K5 | One historical chain-position gap acknowledged in `novapay_test` (cause fixed by migration 018) | Low, disclosed |
| K6 | Scratch databases left for you to drop manually: `novapay_clean_check`, `novapay_clean_check2`; `novapay_test` keeps growing (immutable data) | Housekeeping |
| K7 | Reporting cost grows with data: balance sheet ~308 ms and hot-account statement ~141 ms at 500k synthetic entries; whole-range totals are O(entries) | Low |
| K8 | Spec PDF was not re-audited line by line in this verification; compliance rests on the earlier stage reviews and tests | Process gap |
| K9 | Archive partitions pre-created to Dec 2027; `manage_partitions.py create` must be scheduled; health reports missing partitions | Operational |
| K10 | ~~Reconciliation GET wrote a `system_checks` row~~ **FIXED**; the explicit admin POST records one (the final deployment check posted once to `novapay`, by design) | Trivial |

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
* Authorisation: now enforced on every endpoint (addendum); depends on the IdP issuing `sub` = account owner reference
* Authentication: JWT HS256 mode implemented and tested; production IdP integration not done
* Backup/recovery: logical dump/restore proven; no PITR, off-site, or production-size timing
* Zero-downtime: shown for one concurrent index under light load only
* Spec conformance: tested extensively, not re-audited against the PDF in this pass (K8)
* Performance: measured at 500k synthetic entries on one machine; no multi-instance data

### NOT IMPLEMENTED
* Rate limiting; TLS; token revocation; RS256/JWKS; least-privilege database role
* WAL archiving / PITR; automated scheduling of partition/archive/verification jobs
* Physical purge of >10-year data (report-only by design)

### NEEDS EXTERNAL CONFIGURATION
* Identity provider + gateway (TLS, rate limiting, header stripping); secret manager; production `NOVAPAY_*` settings
* Backup storage, PITR, monitoring/alerting, job scheduler
* Production-sized hardware, pool sizing, multi-instance load test

## 10. Documentation index
`README.md` (setup) - `docs/architecture/overview.md` + ADR-003/005/006/007 - `docs/api/endpoint-inventory.md`, `audit-api.md`, `reporting.md` -
`docs/migrations.md` (inventory + rollback + incident) - `docs/performance.md` - `docs/security.md` - `docs/backup-recovery.md` -
`docs/archival.md` - `docs/deployment.md` - `docs/incident-responses/` - this report.
