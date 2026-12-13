"""Stage 8 (A7 cold tier): optional Parquet export, verification and restore.

Same isolation as test_archival_stage8.py: history is simulated inside transactions that are always rolled back, so the
real ledger is never modified. Tests that need `pyarrow` skip when it is not installed (the Docker test image installs it);
the missing-dependency behaviour is tested whether or not it is.
"""

import hashlib
import json
import os
import subprocess
import sys
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import text

from app.errors import ApiError
from app.services import archive_service as svc
from app.utils.hash_chain import calculate_hash
from tests.integration.test_archival_stage8 import APR1, MAR, NOW, REPO, UTC, _acct, build_history, rb  # noqa: F401  (rb is a fixture)


@pytest.fixture
def pa():
    return pytest.importorskip("pyarrow")


def rich_history(db, stamp, amount="10.5000", narrative="coffee", metadata=None, ref=True):
    """Two balanced, correctly chained entries carrying every optional field (narrative, reference, JSON metadata)."""
    cash, liab = _acct(db, "SYS-1001"), _acct(db, "SYS-2001")
    pos, prev = db.execute(text("SELECT chain_position, TRIM(hash) FROM ledger_entries ORDER BY chain_position DESC LIMIT 1")).one()
    j = db.execute(text("""INSERT INTO journal_transactions (transaction_type, idempotency_key, created_by, status, posted_at)
                           VALUES ('TEST', :k, 'p1-parquet', 'POSTED', :t) RETURNING journal_id"""),
                   {"k": f"pq-{uuid.uuid4().hex}", "t": stamp}).scalar_one()
    metadata = metadata if metadata is not None else {"zeta": 1, "alpha": {"nested": [1, 2, "x"]}, "uni": "₹ naïve"}
    ref_id = uuid.uuid4() if ref else None
    amt = Decimal(amount)
    out = []
    for acct, kind in ((cash, "DEBIT"), (liab, "CREDIT")):
        pos += 1
        key = f"pqe-{uuid.uuid4().hex}"
        data = {"journal_id": str(j), "account_id": acct, "entry_type": kind, "amount": amt, "currency": "INR",
                "effective_date": stamp.astimezone(UTC), "created_by": "p1-parquet", "reference_type": "INVOICE" if ref else None,
                "reference_id": ref_id, "narrative": narrative, "metadata": metadata, "idempotency_key": key}
        h = calculate_hash(data, prev)
        db.execute(text("""INSERT INTO ledger_entries (journal_id, account_id, entry_type, amount, currency, created_by,
                effective_date, posted_at, hash, previous_hash, idempotency_key, chain_position, metadata,
                reference_type, reference_id, narrative) OVERRIDING SYSTEM VALUE
                VALUES (:j, :a, :k, :amt, 'INR', 'p1-parquet', :t, :t, :h, :p, :ik, :pos, CAST(:md AS jsonb), :rt, :rid, :nar)"""),
                   {"j": j, "a": acct, "k": kind, "amt": amt, "t": stamp, "h": h, "p": prev, "ik": key, "pos": pos,
                    "md": json.dumps(metadata), "rt": "INVOICE" if ref else None, "rid": ref_id, "nar": narrative})
        prev = h
        out.append(pos)
    return out


def hot_fingerprint(db, year=2019, month=3):
    return db.execute(text("""SELECT count(*), md5(string_agg(hash, '' ORDER BY chain_position)) FROM ledger_entries
        WHERE effective_date >= make_timestamptz(:y, :m, 1, 0, 0, 0, 'UTC')
          AND effective_date < make_timestamptz(:y, :m, 1, 0, 0, 0, 'UTC') + interval '1 month'"""), {"y": year, "m": month}).one()


def export(db, tmp, fmt="parquet", year=2019, month=3):
    svc.archive_month(db, year, month, "t", NOW)
    return svc.export_cold(db, year, month, tmp, "t", NOW, fmt=fmt)


# ============================================================ correctness, schema, precision, metadata
def test_parquet_export_is_verifiable_typed_and_matches_the_csv_digest(rb, tmp_path, pa):
    import pyarrow.parquet as pq
    build_history(rb, [MAR])
    r = export(rb, tmp_path / "p")
    f = Path(r["file"])
    assert r["created"] and r["rows"] == 2 and f.name == "ledger_2019_03.parquet"
    assert svc.verify_cold_file(f)["status"] == "VERIFIED"
    side = json.loads(Path(str(f) + ".manifest.json").read_text())
    assert side["format"] == "parquet" and side["compression"] == "zstd" and side["rows"] == 2
    assert side["file_sha256"] == hashlib.sha256(f.read_bytes()).hexdigest() == r["sha256"]

    schema = pq.read_schema(f)
    assert [x.name for x in schema] == svc.COLUMNS
    assert str(schema.field("amount").type) == "decimal128(19, 4)"
    for c in ("effective_date", "posted_at", "created_at"):
        assert str(schema.field(c).type) == "timestamp[us, tz=UTC]"
    assert pq.ParquetFile(f).metadata.row_group(0).column(0).compression == "ZSTD"
    meta = {k.decode(): v.decode() for k, v in schema.metadata.items() if k.startswith(b"novapay.")}
    assert meta["novapay.content_digest"] == side["content_digest"] and meta["novapay.month"] == "2019-03"
    assert int(meta["novapay.min_chain_position"]) == side["min_chain_position"]

    # The CSV form of the SAME month yields the SAME digest: the format cannot change what is being attested.
    assert svc._digest_rows(svc._read_any(f)[1]) == side["content_digest"]


def test_decimals_timestamps_and_optional_metadata_survive_exactly(rb, tmp_path, pa):
    import pyarrow.parquet as pq
    ist = timezone(timedelta(hours=5, minutes=30))
    stamp = datetime(2019, 3, 10, 18, 4, 56, 123456, tzinfo=ist)             # same instant as 12:34:56.123456 UTC
    rich_history(rb, stamp, amount="0.0001")
    rich_history(rb, stamp + timedelta(days=1), amount="999999999999999.9999", narrative=None, ref=False, metadata={})
    r = export(rb, tmp_path)
    t = pq.read_table(r["file"])
    rows = t.to_pylist()
    assert [x["amount"] for x in rows] == [Decimal("0.0001")] * 2 + [Decimal("999999999999999.9999")] * 2
    assert all(isinstance(x["amount"], Decimal) for x in rows)               # exact decimals, never floats
    assert rows[0]["effective_date"] == stamp and rows[0]["effective_date"].utcoffset() == timedelta(0)
    assert rows[0]["effective_date"].microsecond == 123456
    assert rows[0]["narrative"] == "coffee" and rows[0]["reference_type"] == "INVOICE" and rows[0]["created_by"] == "p1-parquet"
    assert json.loads(rows[0]["metadata"]) == {"zeta": 1, "alpha": {"nested": [1, 2, "x"]}, "uni": "₹ naïve"}
    # canonical JSON: sorted keys, no spaces, ASCII-escaped exactly like the CSV export (so both formats hash alike)
    assert rows[0]["metadata"] == '{"alpha":{"nested":[1,2,"x"]},"uni":"\\u20b9 na\\u00efve","zeta":1}'
    assert rows[2]["narrative"] is None and rows[2]["reference_id"] is None and rows[2]["metadata"] == "{}"   # NULL stays NULL
    assert [x["chain_position"] for x in rows] == sorted(x["chain_position"] for x in rows)
    assert all(len(x["hash"]) == 64 and len(x["previous_hash"]) == 64 for x in rows)
    assert svc.verify_cold_file(r["file"])["status"] == "VERIFIED"


# ============================================================ determinism and repeat execution
def test_same_rows_give_identical_bytes_and_a_repeat_export_is_a_no_op(rb, tmp_path, pa):
    build_history(rb, [MAR])
    r = export(rb, tmp_path / "a")
    again = svc.export_cold(rb, 2019, 3, tmp_path / "b", "t", NOW, fmt="parquet")
    assert again["created"] is False and again["file_name"] == "ledger_2019_03.parquet"
    assert rb.execute(text("SELECT count(*) FROM archive_cold_exports WHERE file_name = 'ledger_2019_03.parquet'")).scalar_one() == 1

    start, end = svc.month_bounds(2019, 3)
    m = svc._manifest(rb, start)
    rows = list(svc._rows(rb, "ledger_entries_archive", start, end))
    svc._write_parquet(tmp_path / "x.parquet", rows, svc._parquet_meta(start, m))
    svc._write_parquet(tmp_path / "y.parquet", rows, svc._parquet_meta(start, m))
    assert (tmp_path / "x.parquet").read_bytes() == (tmp_path / "y.parquet").read_bytes() == Path(r["file"]).read_bytes()
    assert not list(tmp_path.rglob("*.tmp"))


def test_one_cold_format_per_month_and_unknown_formats_are_refused(rb, tmp_path, pa):
    build_history(rb, [MAR])
    export(rb, tmp_path, fmt="csv")
    with pytest.raises(ApiError) as e:
        svc.export_cold(rb, 2019, 3, tmp_path, "t", NOW, fmt="parquet")
    assert e.value.code == "TXN_4309" and not (tmp_path / "ledger_2019_03.parquet").exists()
    assert svc.export_cold(rb, 2019, 3, tmp_path, "t", NOW)["created"] is False        # csv repeat still fine
    with pytest.raises(ApiError) as e:
        svc.export_cold(rb, 2019, 3, tmp_path, "t", NOW, fmt="orc")
    assert e.value.code == "TXN_4310"


def test_csv_export_is_unchanged_by_the_parquet_work(rb, tmp_path):
    build_history(rb, [MAR])
    svc.archive_month(rb, 2019, 3, "t", NOW)
    r = svc.export_cold(rb, 2019, 3, tmp_path, "t", NOW)                      # default format
    f = Path(r["file"])
    assert f.name == "ledger_2019_03.csv.gz" and svc.verify_cold_file(f)["status"] == "VERIFIED"
    side = json.loads(Path(str(f) + ".manifest.json").read_text())
    assert "format" not in side and "compression" not in side


# ============================================================ failure handling
def test_missing_pyarrow_is_a_clear_early_refusal_that_touches_nothing(rb, tmp_path, monkeypatch):
    build_history(rb, [MAR])
    svc.archive_month(rb, 2019, 3, "t", NOW)
    before = hot_fingerprint(rb)
    monkeypatch.setitem(sys.modules, "pyarrow", None)                          # makes `import pyarrow` raise ImportError
    monkeypatch.setitem(sys.modules, "pyarrow.parquet", None)
    with pytest.raises(ApiError) as e:
        svc.export_cold(rb, 2019, 3, tmp_path, "t", NOW, fmt="parquet")
    assert e.value.code == "TXN_4308" and "pyarrow" in e.value.message and "--format csv" in e.value.message
    assert not list(tmp_path.glob("*"))                                        # no file, no sidecar, no temp file
    assert rb.execute(text("""SELECT count(*) FROM archive_cold_exports e JOIN archive_manifests m USING (manifest_id)
                              WHERE m.period_start = '2019-03-01+00'""")).scalar_one() == 0
    assert hot_fingerprint(rb) == before
    with pytest.raises(ApiError) as e:                                         # reading a parquet file needs it too
        svc.verify_cold_file(tmp_path / "ledger_2019_03.parquet")
    assert e.value.code == "TXN_4308"
    assert svc.export_cold(rb, 2019, 3, tmp_path, "t", NOW)["created"] is True   # CSV keeps working without pyarrow


def test_a_failed_write_leaves_no_file_no_export_row_and_the_ledger_untouched(rb, tmp_path, pa, monkeypatch):
    import pyarrow.parquet as pq
    build_history(rb, [MAR])
    svc.archive_month(rb, 2019, 3, "t", NOW)
    before = hot_fingerprint(rb)

    def boom(*a, **k):
        Path(str(a[1]) if len(a) > 1 else "x").write_bytes(b"partial")        # a half-written temp file
        raise OSError("disk full")
    monkeypatch.setattr(pq, "write_table", boom)
    with pytest.raises(OSError):
        svc.export_cold(rb, 2019, 3, tmp_path, "t", NOW, fmt="parquet")
    assert not list(tmp_path.glob("ledger_2019_03.parquet*")) and not list(tmp_path.glob("*.tmp"))
    assert rb.execute(text("""SELECT count(*) FROM archive_cold_exports e JOIN archive_manifests m USING (manifest_id)
                              WHERE m.period_start = '2019-03-01+00'""")).scalar_one() == 0
    assert hot_fingerprint(rb) == before
    monkeypatch.undo()
    assert svc.export_cold(rb, 2019, 3, tmp_path, "t", NOW, fmt="parquet")["created"] is True      # the retry succeeds


def test_hot_and_too_young_months_are_still_refused_for_parquet(rb, tmp_path, pa):
    with pytest.raises(ApiError) as e:
        svc.export_cold(rb, 2026, 8, tmp_path, "t", NOW, fmt="parquet")
    assert e.value.code == "TXN_4302" and not list(tmp_path.glob("*"))


def test_export_never_modifies_the_hot_ledger(rb, tmp_path, pa):
    build_history(rb, [MAR, MAR + timedelta(days=2)])
    svc.archive_month(rb, 2019, 3, "t", NOW)
    before = hot_fingerprint(rb)
    svc.export_cold(rb, 2019, 3, tmp_path, "t", NOW, fmt="parquet")
    assert hot_fingerprint(rb) == before and before[0] == 4


# ============================================================ corruption, schema drift, restore
def test_corrupt_altered_and_schema_drifted_parquet_files_fail_verification(rb, tmp_path, pa):
    import pyarrow as pyarrow_
    import pyarrow.parquet as pq
    build_history(rb, [MAR])
    f = Path(export(rb, tmp_path)["file"])
    good = f.read_bytes()

    bad = bytearray(good); bad[len(bad) // 2] ^= 0xFF                          # bit flip inside the file
    f.write_bytes(bytes(bad))
    res = svc.verify_cold_file(f)
    assert res["status"] == "FAILED" and {x["type"] for x in res["errors"]} & {"FILE_SHA_MISMATCH", "UNREADABLE_FILE"}
    f.write_bytes(good[: len(good) // 2])                                      # truncation
    assert svc.verify_cold_file(f)["status"] == "FAILED"
    f.write_bytes(good)

    start, end = svc.month_bounds(2019, 3)
    m = svc._manifest(rb, start)
    rows = [dict(r) for r in svc._rows(rb, "ledger_entries_archive", start, end)]
    rows[0]["amount"] = Decimal("99.5000")                                     # valid Parquet, altered amount
    svc._write_parquet(f, rows, svc._parquet_meta(start, m))
    res = svc.verify_cold_file(f)
    assert res["status"] == "FAILED" and {x["type"] for x in res["errors"]} >= {"FILE_SHA_MISMATCH", "DIGEST_MISMATCH"}

    drift = pyarrow_.table({"entry_id": ["x"]})                                # wrong schema altogether
    pq.write_table(drift, f)
    assert {x["type"] for x in svc.verify_cold_file(f)["errors"]} >= {"SCHEMA_MISMATCH"}
    f.write_bytes(good)
    assert svc.verify_cold_file(f)["status"] == "VERIFIED"


def test_restore_rebuilds_a_lost_warm_partition_from_a_parquet_file(rb, tmp_path, pa):
    stamp = datetime(2019, 3, 10, 12, 34, 56, 123456, tzinfo=UTC)
    rich_history(rb, stamp, amount="12.3456")
    rich_history(rb, stamp + timedelta(days=3), amount="7.0001", narrative="rent", metadata={"k": [1, 2]})
    f = export(rb, tmp_path)["file"]
    assert svc.detach_partition(rb, 2019, 3, NOW)["kept_as_table"] is True       # parquet export satisfies the detach gate
    rb.execute(text("ALTER TABLE ledger_entries_archive_2019_03 RENAME TO lost_partition_copy"))
    assert rb.execute(text("SELECT COUNT(*) FROM ledger_entries_archive")).scalar_one() == 0

    res = svc.restore_from_cold(rb, f, "t")
    assert res["restored"] == 4 and res["verification"] == "VERIFIED"           # re-verified against the HOT rows, byte for byte
    assert svc.verify_archive(rb, 2019, 3)["status"] == "VERIFIED"
    assert svc.restore_from_cold(rb, f, "t")["restored"] == 0                   # idempotent


# ============================================================ CLI
def _run(*args):
    return subprocess.run([sys.executable, str(REPO / "scripts" / "archive_partition.py"), *args],
                          capture_output=True, text=True, env=os.environ.copy(), timeout=120)


def test_cli_parquet_flag_is_validated_and_hot_months_are_refused(tmp_path):
    assert _run("export-cold", "2019-03", "--out-dir", str(tmp_path), "--format", "orc").returncode == 2
    p = _run("export-cold", "2026-12", "--out-dir", str(tmp_path), "--format", "parquet")
    assert p.returncode == 1 and "REFUSED" in p.stderr and not list(tmp_path.glob("*"))
    assert "--format" in _run("export-cold", "--help").stdout


def test_cli_verify_file_works_offline_for_parquet(rb, tmp_path, pa):
    build_history(rb, [MAR])
    f = Path(export(rb, tmp_path)["file"])
    p = _run("verify-file", str(f))
    assert p.returncode == 0, p.stderr
    assert json.loads(p.stdout)["status"] == "VERIFIED"
    good = f.read_bytes()
    # Several corruption positions, each in a fresh process: a corrupted file must exit 1 cleanly. (A threaded read once
    # made ~6% of these abort at interpreter exit with SIGABRT, exit code -6, after printing the correct result.)
    for pos in range(7, len(good), max(len(good) // 9, 1)):
        bad = bytearray(good); bad[pos] ^= 0xFF
        f.write_bytes(bytes(bad))
        p = _run("verify-file", str(f))
        assert p.returncode == 1 and json.loads(p.stdout)["status"] == "FAILED", (pos, p.returncode, p.stderr[-200:])
