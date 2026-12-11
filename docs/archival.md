# Archival guide (hot / warm / cold)

Design and rationale: `docs/architecture/ADR-003-data-retention-policy.md`.
**Archival never deletes ledger rows.** The hot table keeps every entry; the warm tier is a verified copy.

Policy constants (`app/services/archive_service.py`): HOT <= 90 days, WARM <= 7 years, COLD beyond,
minimum retention 10 years. Every command accepts `--as-of <ISO date>` to evaluate the policy at another
date (used by tests and dry runs); no command ever waits for real time to pass.

All commands need `DATABASE_URL`. Exit codes: 0 success, 1 refused (policy/verification), 2 usage or connection.

## Monthly routine (warm tier)

```
python scripts/manage_partitions.py create --months-ahead 6     # make sure future partitions exist
python scripts/manage_partitions.py list                         # tier of every month
python scripts/archive_partition.py archive 2026-08 --dry-run    # prove it would verify; leaves no trace
python scripts/archive_partition.py archive 2026-08              # copy + verify + write manifest
python scripts/archive_partition.py verify  2026-08              # re-verify at any later time
```

`archive` is idempotent (re-running returns the existing manifest), refuses months still inside the hot
window (TXN_4300) and discards the copy if verification fails (TXN_4301). `--dry-run` runs the whole
flow in a transaction it rolls back.

## What `verify` checks

Row count and content digest vs. the manifest; hot-vs-archive `EXCEPT` both directions; each row's hash
recomputed from its own fields; each row's `previous_hash` equals the hash of the preceding entry.
A single flipped byte anywhere fails the month (mutation-tested in `test_archival_stage8.py`).

## Cold tier (> 7 years)

```
python scripts/archive_partition.py export-cold 2018-03 --out-dir ./cold --as-of 2026-12-01
python scripts/archive_partition.py verify-file ./cold/<file>.csv.gz
python scripts/manage_partitions.py detach 2018-03 --as-of 2026-12-01
```

The export is a deterministic gzip CSV plus a manifest recording SHA-256 and row count (also stored in
`archive_cold_exports`).

**Parquet (optional, A7.1 "compressed Parquet files").** Add `--format parquet` to `export-cold` (default stays `csv`):

```
pip install -r backend/requirements-parquet.txt                 # optional; the application never imports pyarrow
python scripts/archive_partition.py export-cold 2018-03 --out-dir ./cold --as-of 2026-12-01 --format parquet
python scripts/archive_partition.py verify-file ./cold/ledger_2018_03.parquet
python scripts/archive_partition.py restore ./cold/ledger_2018_03.parquet [--dry-run]
```

`verify-file` and `restore` pick the reader from the file suffix. The Parquet file has the same 18 columns as the CSV, typed:
`amount` is `decimal128(19,4)` (exact, never float), the three timestamps are UTC microsecond timestamps (PostgreSQL stores instants,
so nothing is lost), `account_id`/`chain_position` are int64, `metadata` is its canonical JSON text, NULL stays NULL. It is zstd
compressed, one row group, dictionary encoding off, no wall-clock values, so the same rows give the same bytes (for one pyarrow
version). The file footer also carries the month, content digest and chain range; the sidecar adds `format` and `compression`.
Verification uses the **same content digest as the CSV**, so the format cannot change what is attested, and checks the file SHA-256,
row count, schema and footer metadata. Without `pyarrow` the command is refused (`TXN_4308`, exit 1) before any file or row is touched;
CSV keeps working. One cold export is recorded per month in one format (`UNIQUE(manifest_id)`): asking for the other format afterwards is
refused (`TXN_4309`). Writing goes through a temp file, so a failed export leaves no partial file and no export row; the hot ledger is
never written. Limitation shared with CSV: an empty-string narrative restores as NULL (NULL and '' are not distinguished on restore). `detach` is refused unless the month is COLD, manifested and exported, and it
**detaches (never drops)** the partition table; the hot rows remain. Copy exported files to
write-once/off-site storage and record their location outside the database.

## Recovery

```
python scripts/archive_partition.py verify-file ./cold/<file>.csv.gz     # integrity of the file
python scripts/archive_partition.py restore ./cold/<file>.csv.gz --dry-run
python scripts/archive_partition.py restore ./cold/<file>.csv.gz
```

`restore` re-creates archive rows from the file (re-attaching a detached partition if needed), then runs
`verify_archive`; a failed verification rolls back. Because hot rows are never removed, restore is needed
only after a detached/exported month was lost from the archive tier.

## Purging (not automated)

`python scripts/manage_partitions.py purge-report` lists months older than the 10-year minimum. It only
reports. Deleting anything is a legal/compliance decision, requires exported + verified cold files, and
must be performed manually and recorded; the immutability triggers are never disabled for it.
