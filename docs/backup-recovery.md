# Backup and recovery

The ledger is the system of record. A backup you have not restored and verified is not a backup.

## What to back up

* The PostgreSQL database (all tables; the hash chain lives in `ledger_entries` + `ledger_chain_state`).
* Cold-export files and their manifests (`archive_partition.py export-cold`), kept off-site, write-once.
* Application configuration/secrets from your secret manager (never from the repo).

## Logical backup (works with this repo's compose stack)

```
docker compose exec -T db pg_dump -U novapay -Fc novapay > novapay_$(date +%Y%m%d).dump
```

PowerShell: `docker compose exec -T db pg_dump -U novapay -Fc novapay | Set-Content -AsByteStream novapay.dump`
(on Windows PowerShell 5.1 use `cmd /c "docker compose exec -T db pg_dump -U novapay -Fc novapay > novapay.dump"`
to avoid text re-encoding of the binary stream).

`pg_dump` is consistent without stopping writers. For point-in-time recovery enable WAL archiving
(`archive_mode`, `archive_command`) and take base backups with `pg_basebackup`; PITR is a platform concern and is
**not configured by this repository** - do not assume it exists.

## Restore - always into a NEW database

```
docker compose exec -T db createdb -U novapay novapay_restore
docker compose exec -T db pg_restore -U novapay -d novapay_restore --no-owner < novapay.dump
$env:DATABASE_URL="postgresql+psycopg://novapay:<password>@localhost:5434/novapay_restore"
python scripts/verify_hashes.py                 # must exit 0
python scripts/migrate.py status                # no PENDING / CHECKSUM_MISMATCH
```

Then run the trial balance, reconciliation and `/audit/anomalies` against it. Only after all pass, switch
the application over (change `DATABASE_URL`). Never restore over the live database, never `DROP DATABASE`,
never `docker compose down -v` (deletes the data volume).

## Verification cadence

* Every backup: restore into a scratch database and run `scripts/verify_hashes.py`.
* Daily: `scripts/verify_hashes.py` (read-only, exit code 0/1/2) and `GET /api/v1/health`.
* Monthly: archive the newly eligible month and `verify` earlier ones.

## Restore drill (measured, Stage 8)

`pg_dump -Fc` of `novapay_test` (51,461 ledger entries, 13.3 MB dump) took 5 s; `pg_restore` into a fresh
disposable PostgreSQL 16 container took 6 s; `scripts/verify_hashes.py` on the restored copy: VERIFIED, 51,461
entries, exit 0; `migrate.py status`: no pending/mismatched files; the gap acknowledgement row was restored.
One drill on a small dataset on a laptop - repeat with production-sized data to learn your real RTO.

## Recovery objectives

Not measured in this project. Define RPO/RTO with your platform (WAL archiving gives near-zero RPO; a logical
dump gives RPO = dump interval). Record restore duration from a real drill here once performed.

## Release verification (Stage 8 final) - what was and was not proven

Verified with real commands: `pg_dump -Fc` of `novapay_test` (59,815 entries, 15.5 MB) and `novapay`; TOC readable
(`pg_restore --list`); a deliberately corrupted copy was **rejected** by `pg_restore` ("incorrect data check");
the good dump restored into a fresh throw-away container with identical entry count (59,815), max position
(59,817), chain-head hash, journal count (19,477), snapshot count (119) and migration count (21) to the source;
`verify_hashes.py` on the restore: VERIFIED, 0 failed; the immutability trigger still rejected a DELETE.

Not proven / limits: restore was into a separate container, not by the documented `createdb` path on the compose
server (that would leave a scratch database that this project's rules do not let us drop); no WAL/PITR, so recovery
point = last dump; no restore-time measurement at production size; no encrypted or off-site backup storage; the
dump contains all data, so protect it like the database itself.
