"""Retention tiers, verified archival, cold export and partition management.

Design (ADR-003): the hot table `ledger_entries` is never partitioned, never
shrunk and remains the single hash-chain authority. Closed months are COPIED
into the monthly-partitioned warm table `ledger_entries_archive`, with every
column (including `hash` / `previous_hash`) preserved byte-for-byte and proven
equal by SET comparison, row count and a content digest recorded in an
append-only manifest. Cold storage is a deterministic gzip-CSV file with a
sidecar manifest and SHA-256; with `fmt="parquet"` the same month is written as one
compressed, typed Parquet file (optional `pyarrow`, imported lazily, never required
for normal operation). Nothing here deletes or updates ledger rows.

All functions take a Session and DO NOT COMMIT; callers decide (this makes the
whole flow testable inside a rolled-back transaction).

Tiers by entry age (`as_of` is injectable so the policy can be exercised):
    HOT   age <= 90 days             (hot table, full indexing)
    WARM  90 days < age <= 7 years   (monthly archive partitions)
    COLD  age > 7 years              (exported file; warm partition detachable)
    Regulatory minimum retention is 10 years: no function here purges or drops
    data; `purge_candidates` only REPORTS months older than 10 years.
"""

import csv
import gzip
import hashlib
import io
import json
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

from sqlalchemy import text

from app.errors import ApiError
from app.services.audit_service import HASH_PREFIX_LEN, match_hash_format

HOT_DAYS = 90
WARM_YEARS = 7
MIN_RETENTION_YEARS = 10
EXPORT_FORMAT_VERSION = 1
EXPORT_FORMATS = ("csv", "parquet")
PARQUET_COMPRESSION = "zstd"
PARQUET_SUFFIX = ".parquet"

COLUMNS = ["entry_id", "journal_id", "account_id", "entry_type", "amount",
           "currency", "effective_date", "posted_at", "created_by",
           "reference_type", "reference_id", "narrative", "hash",
           "previous_hash", "metadata", "created_at", "idempotency_key",
           "chain_position"]
_COL_SQL = ", ".join(COLUMNS)


class ArchiveError(ApiError):
    def __init__(self, code, message, details=None):
        super().__init__(422, "ARCHIVE_ERROR", code, message, details)


# ----------------------------------------------------------------- policy

def utc_now():
    return datetime.now(timezone.utc)


def month_bounds(year: int, month: int):
    start = datetime(year, month, 1, tzinfo=timezone.utc)
    end = (datetime(year + 1, 1, 1, tzinfo=timezone.utc) if month == 12
           else datetime(year, month + 1, 1, tzinfo=timezone.utc))
    return start, end


def _years_ago(moment: datetime, years: int) -> datetime:
    try:
        return moment.replace(year=moment.year - years)
    except ValueError:                      # Feb 29
        return moment.replace(year=moment.year - years, day=28)


def tier_for(effective_date: datetime, as_of: datetime | None = None) -> str:
    as_of = as_of or utc_now()
    if effective_date >= as_of - timedelta(days=HOT_DAYS):
        return "HOT"
    if effective_date >= _years_ago(as_of, WARM_YEARS):
        return "WARM"
    return "COLD"


def month_tier(year: int, month: int, as_of: datetime | None = None) -> str:
    """Tier of a whole month = tier of its NEWEST instant, so a month only
    leaves a tier once every entry in it has."""
    _, end = month_bounds(year, month)
    return tier_for(end - timedelta(microseconds=1), as_of)


def purge_candidates(db, as_of=None):
    """REPORT-ONLY: manifested months older than the 10-year minimum. This
    system never deletes; removal is a manual, audited decision."""
    as_of = as_of or utc_now()
    cutoff = _years_ago(as_of, MIN_RETENTION_YEARS)
    rows = db.execute(text("""
        SELECT m.period_start, m.row_count, (c.export_id IS NOT NULL) AS cold
        FROM archive_manifests m LEFT JOIN archive_cold_exports c USING (manifest_id)
        WHERE m.period_end <= :c ORDER BY m.period_start"""), {"c": cutoff}).all()
    return [{"month": r[0].strftime("%Y-%m"), "rows": r[1], "cold_exported": r[2]}
            for r in rows]


# -------------------------------------------------------------- primitives

def _digest_line(r) -> str:
    return "|".join([
        str(r["chain_position"]), str(r["entry_id"]), str(r["hash"] or "").strip(),
        str(r["previous_hash"] or "").strip(), format(Decimal(r["amount"]), ".4f"),
        r["entry_type"], str(r["account_id"]), r["currency"].strip(),
        r["effective_date"].astimezone(timezone.utc).isoformat()])


def _digest(rows) -> tuple[str, int]:
    h, n = hashlib.sha256(), 0
    for r in rows:
        h.update(_digest_line(r).encode("utf-8"))
        h.update(b"\n")
        n += 1
    return h.hexdigest(), n


def _rows(db, table, start, end):
    return db.execute(text(
        f"SELECT {_COL_SQL} FROM {table} WHERE effective_date >= :s AND effective_date < :e "
        "ORDER BY chain_position"), {"s": start, "e": end}).mappings()


def ensure_partition(db, year: int, month: int) -> str:
    """Create the month's partition if absent; re-ATTACH it if it exists as a
    detached table (e.g. after a cold detach followed by a restore)."""

    name = db.execute(text("SELECT ensure_ledger_archive_partition(:d)"),
                      {"d": date(year, month, 1)}).scalar_one()
    attached = db.execute(text("""
        SELECT 1 FROM pg_inherits WHERE inhrelid = to_regclass(:n)
          AND inhparent = 'ledger_entries_archive'::regclass"""), {"n": name}).scalar()
    if not attached:
        start, end = month_bounds(year, month)
        db.execute(text(
            f'ALTER TABLE ledger_entries_archive ATTACH PARTITION "{name}" '
            f"FOR VALUES FROM ('{start:%Y-%m-%d} 00:00:00+00') "
            f"TO ('{end:%Y-%m-%d} 00:00:00+00')"))
    return name


def _manifest(db, start):
    return db.execute(text("SELECT * FROM archive_manifests WHERE period_start = :s"),
                      {"s": start}).mappings().first()


# ------------------------------------------------------------------ archive

def archive_month(db, year: int, month: int, actor: str, as_of=None):
    """Copy one closed month hot -> warm and record a manifest. Idempotent: an
    already-archived month is re-verified and returned. Returns (manifest, created)."""

    as_of = as_of or utc_now()
    start, end = month_bounds(year, month)
    tier = month_tier(year, month, as_of)
    if tier == "HOT":
        raise ArchiveError("TXN_4300",
                           f"{start:%Y-%m} is still inside the {HOT_DAYS}-day hot window "
                           "and cannot be archived yet.",
                           {"month": f"{start:%Y-%m}", "tier": tier})

    existing = _manifest(db, start)
    if existing:
        return existing, False

    ensure_partition(db, year, month)
    # Lock the month against concurrent archivers of the same month.
    db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"),
               {"k": f"archive:{start:%Y-%m}"})
    if _manifest(db, start):
        return _manifest(db, start), False

    db.execute(text(f"""
        INSERT INTO ledger_entries_archive ({_COL_SQL})
        SELECT {_COL_SQL} FROM ledger_entries
        WHERE effective_date >= :s AND effective_date < :e
        ORDER BY chain_position"""), {"s": start, "e": end})

    digest, count = _digest(_rows(db, "ledger_entries", start, end))
    stats = db.execute(text("""
        SELECT MIN(chain_position), MAX(chain_position) FROM ledger_entries
        WHERE effective_date >= :s AND effective_date < :e"""), {"s": start, "e": end}).one()
    first_hash = last_hash = None
    if count:
        first_hash = db.execute(text("SELECT hash FROM ledger_entries WHERE chain_position=:p"),
                                {"p": stats[0]}).scalar()
        last_hash = db.execute(text("SELECT hash FROM ledger_entries WHERE chain_position=:p"),
                               {"p": stats[1]}).scalar()
    db.execute(text("""
        INSERT INTO archive_manifests
          (period_start, period_end, row_count, min_chain_position, max_chain_position,
           first_entry_hash, last_entry_hash, content_digest, archived_by)
        VALUES (:s, :e, :n, :mn, :mx, :fh, :lh, :d, :u)"""),
        {"s": start, "e": end, "n": count, "mn": stats[0], "mx": stats[1],
         "fh": first_hash, "lh": last_hash, "d": digest, "u": actor})

    result = verify_archive(db, year, month)
    if result["status"] != "VERIFIED":
        raise ArchiveError("TXN_4301", "Archive verification failed; the copy was "
                           "not kept.", {"errors": result["errors"][:10]})
    return _manifest(db, start), True


def verify_archive(db, year: int, month: int) -> dict:
    """Prove the warm copy is faithful. Read-only. Checks: manifest exists; row
    count; content digest; full-row equality with the hot table (both ways)
    while hot rows exist; every row's hash recomputes from its fields; every
    row's previous_hash equals the hash of position-1 (hot or archive)."""

    start, end = month_bounds(year, month)
    m = _manifest(db, start)
    errors = []
    if m is None:
        return {"status": "FAILED", "month": f"{start:%Y-%m}",
                "errors": [{"type": "NO_MANIFEST", "message": "Month was never archived."}]}

    digest, count = _digest(_rows(db, "ledger_entries_archive", start, end))
    if count != m["row_count"]:
        errors.append({"type": "ROW_COUNT_MISMATCH",
                       "message": f"archive has {count}, manifest says {m['row_count']}"})
    if digest != m["content_digest"].strip():
        errors.append({"type": "DIGEST_MISMATCH",
                       "message": "archive content differs from the manifest digest"})

    hot_n = db.execute(text("SELECT COUNT(*) FROM ledger_entries WHERE effective_date >= :s "
                            "AND effective_date < :e"), {"s": start, "e": end}).scalar_one()
    hot_present = hot_n > 0
    if hot_present:
        for label, a, b in (("MISSING_IN_ARCHIVE", "ledger_entries", "ledger_entries_archive"),
                            ("EXTRA_IN_ARCHIVE", "ledger_entries_archive", "ledger_entries")):
            diff = db.execute(text(f"""
                SELECT chain_position FROM (
                    SELECT {_COL_SQL} FROM {a} WHERE effective_date >= :s AND effective_date < :e
                    EXCEPT
                    SELECT {_COL_SQL} FROM {b} WHERE effective_date >= :s AND effective_date < :e
                ) d ORDER BY 1 LIMIT 20"""), {"s": start, "e": end}).scalars().all()
            for pos in diff:
                errors.append({"type": label, "chain_position": pos,
                               "message": "row differs between hot and archive"})

    # Hash recomputation per row (content integrity) + link to position-1.
    for r in _rows(db, "ledger_entries_archive", start, end):
        entry = SimpleNamespace(
            chain_position=r["chain_position"], journal_id=r["journal_id"],
            account_id=r["account_id"], entry_type=r["entry_type"], amount=r["amount"],
            currency=r["currency"], effective_date=r["effective_date"],
            created_by=r["created_by"], reference_type=r["reference_type"],
            reference_id=r["reference_id"], narrative=r["narrative"],
            entry_metadata=r["metadata"], idempotency_key=r["idempotency_key"],
            entry_hash=(r["hash"] or "").strip() or None,
            previous_hash=(r["previous_hash"] or "").strip() or None)
        if match_hash_format(entry, entry.previous_hash) is None:
            errors.append({"type": "HASH_MISMATCH", "chain_position": r["chain_position"],
                           "message": "stored hash does not recompute from the archived row"})

    # Predecessor is position-1, or - only when an operator-acknowledged gap ends
    # at position-1 (migration 018) - the entry just before that gap.
    broken = db.execute(text("""
        SELECT a.chain_position FROM ledger_entries_archive a
        LEFT JOIN chain_gap_acknowledgements g ON g.gap_end = a.chain_position - 1
        LEFT JOIN LATERAL (
            SELECT hash FROM ledger_entries
              WHERE chain_position = COALESCE(g.gap_start, a.chain_position) - 1
            UNION ALL
            SELECT hash FROM ledger_entries_archive
              WHERE chain_position = COALESCE(g.gap_start, a.chain_position) - 1
            LIMIT 1) p ON TRUE
        WHERE a.effective_date >= :s AND a.effective_date < :e
          AND COALESCE(TRIM(p.hash), '') <> COALESCE(TRIM(a.previous_hash), '')
        ORDER BY 1 LIMIT 20"""), {"s": start, "e": end}).scalars().all()
    for pos in broken:
        errors.append({"type": "BROKEN_HASH_LINK", "chain_position": pos,
                       "message": "previous_hash does not match the hash of position-1"})

    return {"status": "VERIFIED" if not errors else "FAILED", "month": f"{start:%Y-%m}",
            "rows": count, "manifest_rows": m["row_count"], "digest": digest,
            "hot_rows_present": hot_present,
            "chain_range": [m["min_chain_position"], m["max_chain_position"]],
            "errors": errors}


# --------------------------------------------------------------------- cold

def _canonical_csv_row(r) -> list[str]:
    out = []
    for c in COLUMNS:
        v = r[c]
        if v is None:
            out.append("")
        elif c == "amount":
            out.append(format(Decimal(v), ".4f"))
        elif c in ("effective_date", "posted_at", "created_at"):
            out.append(v.astimezone(timezone.utc).isoformat())
        elif c == "metadata":
            out.append(json.dumps(v, sort_keys=True, separators=(",", ":")))
        elif c in ("hash", "previous_hash", "currency"):
            out.append(str(v).strip())
        else:
            out.append(str(v))
    return out


# ------------------------------------------------------------ parquet (optional)

def _pyarrow():
    """Import the optional dependency lazily; a missing package is a clear, early refusal."""
    try:
        import pyarrow as pa
        import pyarrow.parquet as pq
    except ImportError as exc:
        raise ArchiveError(
            "TXN_4308", "Parquet export/verify/restore needs the optional 'pyarrow' package "
            "(pip install -r backend/requirements-parquet.txt). Use --format csv or install it.",
            {"missing_dependency": "pyarrow"}) from exc
    return pa, pq


def _parquet_schema(pa, meta=None):
    """Typed schema: exact NUMERIC(19,4) as decimal128(19,4), timestamptz as UTC microsecond timestamps
    (PostgreSQL stores instants, so UTC loses nothing), JSON metadata as its canonical text."""
    ts = pa.timestamp("us", tz="UTC")
    s_ = pa.string()
    fields = [
        pa.field("entry_id", s_, nullable=False), pa.field("journal_id", s_, nullable=False),
        pa.field("account_id", pa.int64(), nullable=False), pa.field("entry_type", s_, nullable=False),
        pa.field("amount", pa.decimal128(19, 4), nullable=False), pa.field("currency", s_, nullable=False),
        pa.field("effective_date", ts, nullable=False), pa.field("posted_at", ts, nullable=False),
        pa.field("created_by", s_, nullable=False), pa.field("reference_type", s_),
        pa.field("reference_id", s_), pa.field("narrative", s_), pa.field("hash", s_),
        pa.field("previous_hash", s_), pa.field("metadata", s_, nullable=False),
        pa.field("created_at", ts, nullable=False), pa.field("idempotency_key", s_, nullable=False),
        pa.field("chain_position", pa.int64(), nullable=False),
    ]
    assert [f.name for f in fields] == COLUMNS
    schema = pa.schema(fields)
    return schema.with_metadata(meta) if meta else schema


def _parquet_value(c, v):
    if v is None:
        return None
    if c == "amount":
        return Decimal(v).quantize(Decimal("0.0001"))
    if c in ("effective_date", "posted_at", "created_at"):
        return v.astimezone(timezone.utc)
    if c == "metadata":
        return json.dumps(v, sort_keys=True, separators=(",", ":"))
    if c in ("hash", "previous_hash", "currency"):
        return str(v).strip()
    if c in ("account_id", "chain_position"):
        return int(v)
    return str(v)


def _parquet_meta(start, m) -> dict:
    """File-level key/value metadata: month, digest and chain range travel inside the file itself."""
    return {"novapay.format_version": str(EXPORT_FORMAT_VERSION), "novapay.month": f"{start:%Y-%m}",
            "novapay.content_digest": m["content_digest"].strip(),
            "novapay.min_chain_position": str(m["min_chain_position"]),
            "novapay.max_chain_position": str(m["max_chain_position"]),
            "novapay.first_entry_hash": (m["first_entry_hash"] or "").strip(),
            "novapay.last_entry_hash": (m["last_entry_hash"] or "").strip()}


def _write_parquet(path, rows, meta):
    pa, pq = _pyarrow()
    cols = {c: [] for c in COLUMNS}
    for r in rows:
        for c in COLUMNS:
            cols[c].append(_parquet_value(c, r[c]))
    schema = _parquet_schema(pa, meta)
    table = pa.table([pa.array(cols[c], type=schema.field(c).type) for c in COLUMNS], schema=schema)
    tmp = Path(str(path) + ".tmp")
    try:
        # One row group, no dictionary encoding, fixed codec/level, no wall-clock values: same rows -> same bytes
        # (for one pyarrow version; the content digest in the manifest is version independent).
        pq.write_table(table, tmp, compression=PARQUET_COMPRESSION, compression_level=3,
                       use_dictionary=False, row_group_size=max(len(rows), 1), version="2.6")
        tmp.replace(path)
    finally:
        if tmp.exists():
            tmp.unlink()
    return len(rows)


def _read_parquet(path):
    """(sha256 of the file, rows as canonical strings, schema errors, file metadata)."""
    pa, pq = _pyarrow()
    raw = Path(path).read_bytes()
    # Single-threaded on purpose: reading a corrupted file with the default thread pool made the process abort at
    # interpreter exit (SIGABRT, "terminate called without an active exception") even though the failure was reported.
    table = pq.read_table(io.BytesIO(raw), use_threads=False)
    errors = []
    if not table.schema.equals(_parquet_schema(pa), check_metadata=False):
        errors.append({"type": "SCHEMA_MISMATCH"})
        return hashlib.sha256(raw).hexdigest(), [], errors, {}
    meta = {k.decode(): v.decode() for k, v in (table.schema.metadata or {}).items()}
    out = []
    for r in table.to_pylist():
        r = {**r, "metadata": json.loads(r["metadata"])}
        out.append(dict(zip(COLUMNS, _canonical_csv_row(r))))
    return hashlib.sha256(raw).hexdigest(), out, errors, meta


def _is_parquet(path) -> bool:
    return str(path).endswith(PARQUET_SUFFIX)


def export_cold(db, year: int, month: int, out_dir, actor: str, as_of=None, fmt: str = "csv"):
    """Write the month to <out_dir>/ledger_YYYY_MM.csv.gz or .parquet (+ .manifest.json) after
    re-verifying the warm copy, and record an append-only export row.
    The file is deterministic (gzip mtime=0, sorted columns/keys; Parquet: fixed codec, one row group,
    no wall-clock values). Idempotent. One cold export is recorded per month, in one format."""

    if fmt not in EXPORT_FORMATS:
        raise ArchiveError("TXN_4310", f"Unknown export format '{fmt}'; use one of {list(EXPORT_FORMATS)}.")
    if fmt == "parquet":
        _pyarrow()                       # missing dependency: refuse BEFORE any check, file or row is touched
    as_of = as_of or utc_now()
    start, end = month_bounds(year, month)
    if month_tier(year, month, as_of) != "COLD":
        raise ArchiveError("TXN_4302", f"{start:%Y-%m} is not yet older than "
                           f"{WARM_YEARS} years; cold export refused.",
                           {"month": f"{start:%Y-%m}",
                            "tier": month_tier(year, month, as_of)})
    check = verify_archive(db, year, month)
    if check["status"] != "VERIFIED":
        raise ArchiveError("TXN_4303", "Warm copy failed verification; not exporting.",
                           {"errors": check["errors"][:10]})
    m = _manifest(db, start)
    prior = db.execute(text("SELECT file_name FROM archive_cold_exports WHERE manifest_id=:m"),
                       {"m": m["manifest_id"]}).scalar()
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    name = f"ledger_{start:%Y_%m}.csv.gz" if fmt == "csv" else f"ledger_{start:%Y_%m}{PARQUET_SUFFIX}"
    path = out_dir / name
    if prior:
        if _is_parquet(prior) != (fmt == "parquet"):
            raise ArchiveError("TXN_4309", f"{start:%Y-%m} was already exported as '{prior}'; only one cold export "
                               "is recorded per month, so it cannot also be exported as " + fmt + ".",
                               {"existing_file": prior})
        return {"file": str(path), "created": False, "file_name": prior}

    if fmt == "csv":
        buf = io.StringIO()
        w = csv.writer(buf, lineterminator="\n")
        w.writerow(COLUMNS)
        n = 0
        for r in _rows(db, "ledger_entries_archive", start, end):
            w.writerow(_canonical_csv_row(r))
            n += 1
        with open(path, "wb") as raw:
            with gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as gz:
                gz.write(buf.getvalue().encode("utf-8"))
    else:
        meta = _parquet_meta(start, m)
        n = _write_parquet(path, list(_rows(db, "ledger_entries_archive", start, end)), meta)
    sha = hashlib.sha256(path.read_bytes()).hexdigest()
    sidecar = {"format_version": EXPORT_FORMAT_VERSION, "file": name, "file_sha256": sha,
               "rows": n, "month": f"{start:%Y-%m}", "content_digest": m["content_digest"].strip(),
               "min_chain_position": m["min_chain_position"],
               "max_chain_position": m["max_chain_position"],
               "first_entry_hash": (m["first_entry_hash"] or "").strip() or None,
               "last_entry_hash": (m["last_entry_hash"] or "").strip() or None,
               "columns": COLUMNS}
    if fmt == "parquet":
        sidecar.update({"format": "parquet", "compression": PARQUET_COMPRESSION})
    (out_dir / (name + ".manifest.json")).write_text(
        json.dumps(sidecar, indent=2, sort_keys=True), encoding="utf-8")
    db.execute(text("""INSERT INTO archive_cold_exports
        (manifest_id, file_name, file_sha256, row_count, exported_by)
        VALUES (:m, :f, :h, :n, :u)"""),
        {"m": m["manifest_id"], "f": name, "h": sha, "n": n, "u": actor})
    return {"file": str(path), "created": True, "file_name": name, "sha256": sha, "rows": n}


def _read_cold(path):
    raw = Path(path).read_bytes()
    with gzip.GzipFile(fileobj=io.BytesIO(raw)) as gz:
        text_ = gz.read().decode("utf-8")
    return hashlib.sha256(raw).hexdigest(), list(csv.DictReader(io.StringIO(text_)))


def _digest_rows(rows):
    h = hashlib.sha256()
    for r in rows:
        h.update("|".join([
            r["chain_position"], r["entry_id"], r["hash"], r["previous_hash"],
            r["amount"], r["entry_type"], r["account_id"], r["currency"],
            r["effective_date"]]).encode("utf-8"))
        h.update(b"\n")
    return h.hexdigest()


def _read_any(path):
    """(sha256, rows as canonical strings, errors, file metadata) for a CSV(.gz) or Parquet cold file."""
    if _is_parquet(path):
        return _read_parquet(path)
    sha, rows = _read_cold(path)
    return sha, rows, [], {}


def verify_cold_file(path) -> dict:
    """Offline check of an exported file against its sidecar (no database).
    CSV and Parquet use the SAME content digest over canonical strings, so the format cannot change the result."""
    path = Path(path)
    if _is_parquet(path):
        _pyarrow()                                    # clear refusal first, even before the sidecar is looked at
    side = json.loads(Path(str(path) + ".manifest.json").read_text(encoding="utf-8"))
    if _is_parquet(path):
        try:
            sha, rows, errors, meta = _read_any(path)
        except Exception as exc:                      # a damaged Parquet file must FAIL verification, not crash
            raw_sha = hashlib.sha256(path.read_bytes()).hexdigest()
            errors = [{"type": "UNREADABLE_FILE", "error": type(exc).__name__}]
            if raw_sha != side["file_sha256"]:
                errors.insert(0, {"type": "FILE_SHA_MISMATCH"})
            return {"status": "FAILED", "rows": 0, "file_sha256": raw_sha, "errors": errors}
        if meta.get("novapay.content_digest") != side["content_digest"]:
            errors.append({"type": "METADATA_MISMATCH"})
    else:
        sha, rows, errors, _meta = _read_any(path)
    if sha != side["file_sha256"]:
        errors.append({"type": "FILE_SHA_MISMATCH"})
    if len(rows) != side["rows"]:
        errors.append({"type": "ROW_COUNT_MISMATCH"})
    if _digest_rows(rows) != side["content_digest"]:
        errors.append({"type": "DIGEST_MISMATCH"})
    return {"status": "VERIFIED" if not errors else "FAILED", "rows": len(rows),
            "file_sha256": sha, "errors": errors}


def restore_from_cold(db, path, actor: str):
    """Disaster recovery of the WARM copy from a cold file: verifies the file,
    ensures the partition, inserts only rows missing from the archive, then
    re-verifies against the manifest. Never touches the hot table."""

    check = verify_cold_file(path)
    if check["status"] != "VERIFIED":
        raise ArchiveError("TXN_4304", "Cold file failed verification.", {"errors": check["errors"]})
    rows = _read_any(path)[1]
    if not rows:
        return {"restored": 0}
    first = datetime.fromisoformat(rows[0]["effective_date"])
    ensure_partition(db, first.year, first.month)
    restored = 0
    for r in rows:
        res = db.execute(text(f"""
            INSERT INTO ledger_entries_archive ({_COL_SQL})
            VALUES (CAST(:entry_id AS uuid), CAST(:journal_id AS uuid), :account_id,
                    :entry_type, :amount, :currency, CAST(:effective_date AS timestamptz),
                    CAST(:posted_at AS timestamptz), :created_by, NULLIF(:reference_type,''),
                    NULLIF(:reference_id,'')::uuid, NULLIF(:narrative,''), NULLIF(:hash,''),
                    NULLIF(:previous_hash,''), CAST(:metadata AS jsonb),
                    CAST(:created_at AS timestamptz), :idempotency_key, :chain_position)
            ON CONFLICT DO NOTHING"""), r)
        restored += res.rowcount
    result = verify_archive(db, first.year, first.month)
    if result["status"] != "VERIFIED":
        raise ArchiveError("TXN_4305", "Restored archive failed verification.",
                           {"errors": result["errors"][:10]})
    return {"restored": restored, "verification": result["status"]}


# --------------------------------------------------------------- partitions

def list_partitions(db, as_of=None):
    as_of = as_of or utc_now()
    rows = db.execute(text("""
        SELECT c.relname, pg_get_expr(c.relpartbound, c.oid),
               pg_total_relation_size(c.oid), c.reltuples::bigint
        FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid
        WHERE i.inhparent = 'ledger_entries_archive'::regclass ORDER BY c.relname""")).all()
    out = []
    for name, bound, size, _ in rows:
        y, mth = int(name[-7:-3]), int(name[-2:])
        start, end = month_bounds(y, mth)
        n = db.execute(text(f'SELECT COUNT(*) FROM "{name}"')).scalar_one()
        man = _manifest(db, start)
        cold = bool(man and db.execute(text(
            "SELECT 1 FROM archive_cold_exports WHERE manifest_id=:m"),
            {"m": man["manifest_id"]}).scalar())
        out.append({"partition": name, "month": f"{y}-{mth:02d}", "rows": n,
                    "size_bytes": size, "tier": month_tier(y, mth, as_of),
                    "archived": man is not None, "cold_exported": cold})
    return out


def live_ledger_is_partitioned(db) -> bool:
    return db.execute(text("SELECT relkind = 'p' FROM pg_class WHERE oid = 'public.ledger_entries'::regclass")).scalar_one()


def create_partitions(db, months_ahead: int = 6, as_of=None, include_live: bool = False):
    """Ensure the current month and `months_ahead` future months exist - for the warm archive AND, when the live ledger
    is natively partitioned (migration 030), for the live ledger_entries table too."""
    as_of = as_of or utc_now()
    created, y, m = [], as_of.year, as_of.month
    live = include_live and live_ledger_is_partitioned(db)
    for i in range(months_ahead + 1):
        yy, mm = y + (m - 1 + i) // 12, (m - 1 + i) % 12 + 1
        name = f"ledger_entries_archive_{yy}_{mm:02d}"
        existed = db.execute(text("SELECT to_regclass(:n)"), {"n": name}).scalar()
        ensure_partition(db, yy, mm)
        if not existed:
            created.append(name)
        if live:
            live_name = f"ledger_entries_{yy}_{mm:02d}"
            live_existed = db.execute(text("SELECT to_regclass(:n)"), {"n": live_name}).scalar()
            db.execute(text("SELECT ensure_ledger_entries_partition(:y, :m)"), {"y": yy, "m": mm})
            if not live_existed:
                created.append(live_name)
    return created


def detach_partition(db, year: int, month: int, as_of=None):
    """Detach (never drop) a warm partition. Allowed only for COLD months that are
    manifested AND have a recorded cold export; the detached table is kept."""

    as_of = as_of or utc_now()
    start, _ = month_bounds(year, month)
    if month_tier(year, month, as_of) != "COLD":
        raise ArchiveError("TXN_4306", f"{start:%Y-%m} is not COLD (older than "
                           f"{WARM_YEARS} years); detach refused.")
    m = _manifest(db, start)
    if m is None or not db.execute(text(
            "SELECT 1 FROM archive_cold_exports WHERE manifest_id=:m"),
            {"m": m["manifest_id"]}).scalar():
        raise ArchiveError("TXN_4307", "Month has no manifest and verified cold export; "
                           "detach refused.")
    name = f"ledger_entries_archive_{year}_{month:02d}"
    db.execute(text(f'ALTER TABLE ledger_entries_archive DETACH PARTITION "{name}"'))
    return {"detached": name, "kept_as_table": True}


def partition_status(db, as_of=None):
    """Health summary: current and next month partitions must exist."""
    as_of = as_of or utc_now()
    need = []
    for i in (0, 1):
        yy, mm = as_of.year + (as_of.month - 1 + i) // 12, (as_of.month - 1 + i) % 12 + 1
        name = f"ledger_entries_archive_{yy}_{mm:02d}"
        need.append((name, db.execute(text("SELECT to_regclass(:n)"), {"n": name}).scalar() is not None))
    total = db.execute(text("SELECT COUNT(*) FROM pg_inherits WHERE inhparent = "
                            "'ledger_entries_archive'::regclass")).scalar_one()
    missing = [n for n, ok in need if not ok]
    live = live_ledger_partition_status(db, as_of)
    return {"status": "OK" if not missing else "WARN", "partitions": total,
            "missing": missing, "live_ledger": live}       # "status" stays the archive status; the live ledger has its own


def live_ledger_partition_status(db, as_of=None):
    """Native partitioning of the live ledger (spec A7.2): current and next month must have a partition, and the DEFAULT
    partition (a safety net for unexpected effective dates) should stay empty."""
    as_of = as_of or utc_now()
    if not live_ledger_is_partitioned(db):
        return {"partitioned": False}
    missing = []
    for i in (0, 1):
        yy, mm = as_of.year + (as_of.month - 1 + i) // 12, (as_of.month - 1 + i) % 12 + 1
        name = f"ledger_entries_{yy}_{mm:02d}"
        if db.execute(text("SELECT to_regclass(:n)"), {"n": name}).scalar() is None:
            missing.append(name)
    parts = db.execute(text("SELECT COUNT(*) FROM pg_inherits WHERE inhparent = 'ledger_entries'::regclass")).scalar_one()
    default_rows = db.execute(text("SELECT COUNT(*) FROM ledger_entries_default")).scalar_one()
    return {"partitioned": True, "status": "OK" if not (missing or default_rows) else "WARN", "partitions": parts - 1,
            "missing": missing, "default_partition_rows": default_rows}
