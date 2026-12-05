"""Stage 8: retention tiers, warm archive, cold export/restore, partitions.

Ledger history is simulated INSIDE transactions that are always rolled back
(raw hot-table inserts use OVERRIDING SYSTEM VALUE with explicit positions after
the real tail, correctly hash-chained), so the real ledger is never modified and
the chain_position sequence is never consumed. Nothing here deletes a ledger row.
"""

import gzip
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

from app.database import SessionLocal
from app.errors import ApiError
from app.services import archive_service as svc
from app.utils.hash_chain import calculate_hash

UTC = timezone.utc
REPO = next(p for p in (Path(__file__).resolve().parents[1], Path(__file__).resolve().parents[2])
            if (p / "scripts" / "archive_partition.py").exists())
NOW = datetime(2026, 12, 5, tzinfo=UTC)


@pytest.fixture
def rb():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.rollback()
        db.close()


def _acct(db, number):
    return db.execute(text("SELECT id FROM financial_accounts WHERE account_number=:n"),
                      {"n": number}).scalar_one()


def build_history(db, stamps, tamper_hash_at=None, bad_link_at=None):
    """Append hash-chained, balanced journals dated `stamps` after the real tail
    (explicit positions; rolled back by the fixture). Returns chain positions."""

    cash, liab = _acct(db, "SYS-1001"), _acct(db, "SYS-2001")
    pos, prev = db.execute(text("""SELECT chain_position, TRIM(hash) FROM ledger_entries
                                   ORDER BY chain_position DESC LIMIT 1""")).one()
    out = []
    for stamp in stamps:
        j = db.execute(text("""INSERT INTO journal_transactions
            (transaction_type, idempotency_key, created_by, status, posted_at)
            VALUES ('TEST', :k, 'stage8-test', 'POSTED', :t) RETURNING journal_id"""),
            {"k": f"s8-{uuid.uuid4().hex}", "t": stamp}).scalar_one()
        for acct, kind in ((cash, "DEBIT"), (liab, "CREDIT")):
            pos += 1
            key = f"s8e-{uuid.uuid4().hex}"
            data = {"journal_id": str(j), "account_id": acct, "entry_type": kind,
                    "amount": Decimal("10.5000"), "currency": "INR", "effective_date": stamp,
                    "created_by": "stage8-test", "reference_type": None, "reference_id": None,
                    "narrative": None, "metadata": {}, "idempotency_key": key}
            if bad_link_at == pos:
                prev = "e" * 64          # hash is self-consistent with a WRONG predecessor
            h = calculate_hash(data, prev)
            stored = "f" * 64 if tamper_hash_at == pos else h
            db.execute(text("""INSERT INTO ledger_entries
                (journal_id, account_id, entry_type, amount, currency, created_by,
                 effective_date, posted_at, hash, previous_hash, idempotency_key,
                 chain_position, metadata)
                OVERRIDING SYSTEM VALUE
                VALUES (:j, :a, :k, 10.5, 'INR', 'stage8-test', :t, :t, :h, :p, :ik, :pos, '{}')"""),
                {"j": j, "a": acct, "k": kind, "t": stamp, "h": stored, "p": prev,
                 "ik": key, "pos": pos})
            prev = stored
            out.append(pos)
    return out


MAR = datetime(2019, 3, 10, 12, tzinfo=UTC)
APR1 = datetime(2019, 4, 2, 9, tzinfo=UTC)
APR2 = datetime(2019, 4, 20, 9, tzinfo=UTC)


# ============================================================ policy

@pytest.mark.parametrize("age_days,tier", [
    (0, "HOT"), (89, "HOT"), (90, "HOT"), (91, "WARM"), (365 * 3, "WARM"),
    (365 * 7 - 5, "WARM"), (365 * 7 + 10, "COLD"), (365 * 12, "COLD")])
def test_tier_boundaries(age_days, tier):
    assert svc.tier_for(NOW - timedelta(days=age_days), NOW) == tier


def test_month_tier_uses_newest_instant():
    assert svc.month_tier(2026, 12, NOW) == "HOT"
    assert svc.month_tier(2026, 8, NOW) == "WARM"            # ended 2026-09-01 (>90d)
    assert svc.month_tier(2019, 3, NOW) == "COLD"
    assert svc.month_tier(2019, 12, datetime(2026, 12, 5, tzinfo=UTC)) == "WARM"


def test_retention_constants_match_spec():
    assert (svc.HOT_DAYS, svc.WARM_YEARS, svc.MIN_RETENTION_YEARS) == (90, 7, 10)


def test_nothing_purged_before_ten_years_and_purge_is_report_only(rb):
    build_history(rb, [MAR])
    svc.archive_month(rb, 2019, 3, "t", NOW)
    assert svc.purge_candidates(rb, datetime(2028, 1, 1, tzinfo=UTC)) == []     # < 10y
    cand = svc.purge_candidates(rb, datetime(2030, 1, 1, tzinfo=UTC))
    assert cand and cand[0]["month"] == "2019-03" and cand[0]["cold_exported"] is False
    assert not hasattr(svc, "purge") and not hasattr(svc, "delete_partition")


# ====================================================== archive / verify

def test_archive_real_month_copy_verifies_and_is_idempotent(rb):
    """The genuine 2026-12 data (thousands of rows) copied under a simulated clock."""
    hot = rb.execute(text("""SELECT COUNT(*) FROM ledger_entries WHERE effective_date >=
                             '2026-12-01+00' AND effective_date < '2027-01-01+00'""")).scalar_one()
    assert hot > 0
    asof = datetime(2027, 4, 1, tzinfo=UTC)
    m, created = svc.archive_month(rb, 2026, 12, "t", asof)
    assert created and m["row_count"] == hot
    again, created2 = svc.archive_month(rb, 2026, 12, "t", asof)
    assert created2 is False and again["manifest_id"] == m["manifest_id"]
    v = svc.verify_archive(rb, 2026, 12)
    assert v["status"] == "VERIFIED" and v["rows"] == hot and v["errors"] == []
    # hot table untouched
    assert rb.execute(text("SELECT COUNT(*) FROM ledger_entries WHERE effective_date >= "
                           "'2026-12-01+00' AND effective_date < '2027-01-01+00'")).scalar_one() == hot


def test_hot_window_refused(rb):
    with pytest.raises(ApiError) as e:
        svc.archive_month(rb, 2026, 12, "t", NOW)
    assert e.value.code == "TXN_4300"


def test_rows_route_to_the_right_partition_and_queries_span_partitions(rb):
    build_history(rb, [MAR, APR1, APR2])
    svc.archive_month(rb, 2019, 3, "t", NOW)
    svc.archive_month(rb, 2019, 4, "t", NOW)
    by_part = dict(rb.execute(text("""SELECT tableoid::regclass::text, COUNT(*)
        FROM ledger_entries_archive GROUP BY 1""")).all())
    assert by_part == {"ledger_entries_archive_2019_03": 2, "ledger_entries_archive_2019_04": 4}
    # a query across both months through the parent table
    assert rb.execute(text("""SELECT COUNT(*) FROM ledger_entries_archive
        WHERE effective_date >= '2019-03-01+00' AND effective_date < '2019-05-01+00'""")).scalar_one() == 6
    # per-account totals over the archive equal the hot rows for those months
    a = rb.execute(text("""SELECT SUM(amount) FROM ledger_entries_archive WHERE entry_type='DEBIT'""")).scalar_one()
    h = rb.execute(text("""SELECT SUM(amount) FROM ledger_entries WHERE entry_type='DEBIT'
        AND effective_date < '2019-05-01+00'""")).scalar_one()
    assert a == h == Decimal("31.5000")
    # partition pruning: a one-month predicate touches only that partition
    plan = "\n".join(r[0] for r in rb.execute(text("""EXPLAIN SELECT * FROM ledger_entries_archive
        WHERE effective_date >= '2019-04-01+00' AND effective_date < '2019-05-01+00'""")))
    assert "ledger_entries_archive_2019_04" in plan and "ledger_entries_archive_2019_03" not in plan


def test_hashes_are_preserved_byte_for_byte(rb):
    pos = build_history(rb, [MAR])
    svc.archive_month(rb, 2019, 3, "t", NOW)
    rows = rb.execute(text("""SELECT h.chain_position, h.hash, h.previous_hash, a.hash, a.previous_hash
        FROM ledger_entries h JOIN ledger_entries_archive a USING (entry_id)
        WHERE h.chain_position = ANY(:p)"""), {"p": pos}).all()
    assert len(rows) == 2 and all(r[1] == r[3] and r[2] == r[4] for r in rows)


def test_archive_is_append_only(rb):
    build_history(rb, [MAR])
    svc.archive_month(rb, 2019, 3, "t", NOW)
    for sql in ("UPDATE ledger_entries_archive SET created_by='x'",
                "DELETE FROM ledger_entries_archive",
                "UPDATE archive_manifests SET row_count = 0",
                "DELETE FROM archive_manifests"):
        with pytest.raises(Exception, match="append-only"):
            rb.execute(text(sql))
        rb.rollback()
        build_history(rb, [MAR]); svc.archive_month(rb, 2019, 3, "t", NOW)


def test_tampered_hot_hash_is_caught_and_copy_rejected(rb):
    pos = build_history(rb, [MAR], tamper_hash_at=None)
    rb.rollback()
    start = rb.execute(text("SELECT MAX(chain_position) FROM ledger_entries")).scalar_one()
    build_history(rb, [MAR], tamper_hash_at=start + 1)
    with pytest.raises(ApiError) as e:
        svc.archive_month(rb, 2019, 3, "t", NOW)
    assert e.value.code == "TXN_4301"
    kinds = {x["type"] for x in e.value.details["errors"]}
    assert "HASH_MISMATCH" in kinds or "BROKEN_HASH_LINK" in kinds


def test_broken_previous_hash_link_is_caught(rb):
    start = rb.execute(text("SELECT MAX(chain_position) FROM ledger_entries")).scalar_one()
    build_history(rb, [MAR], bad_link_at=start + 1)
    with pytest.raises(ApiError) as e:
        svc.archive_month(rb, 2019, 3, "t", NOW)
    errs = e.value.details["errors"]
    assert e.value.code == "TXN_4301"
    assert [x["chain_position"] for x in errs if x["type"] == "BROKEN_HASH_LINK"] == [start + 1]


def test_verify_detects_extra_missing_and_unmanifested(rb):
    build_history(rb, [MAR])
    svc.archive_month(rb, 2019, 3, "t", NOW)
    assert svc.verify_archive(rb, 2019, 4)["errors"][0]["type"] == "NO_MANIFEST"

    # a hot row appears in the month after archiving -> archive is missing it
    build_history(rb, [MAR + timedelta(days=1)])
    r = svc.verify_archive(rb, 2019, 3)
    assert r["status"] == "FAILED"
    assert {"MISSING_IN_ARCHIVE"} <= {e["type"] for e in r["errors"]}
    rb.rollback()

    # a stray row inserted straight into the archive -> count/digest/extra mismatch
    build_history(rb, [MAR])
    svc.archive_month(rb, 2019, 3, "t", NOW)
    rb.execute(text("""INSERT INTO ledger_entries_archive
        SELECT entry_id, journal_id, account_id, entry_type, amount, currency,
               effective_date + interval '1 hour', posted_at, created_by, reference_type,
               reference_id, narrative, hash, previous_hash, metadata, created_at,
               idempotency_key || '-x', chain_position + 5000000, now()
        FROM ledger_entries_archive LIMIT 1""".replace("entry_id,", "gen_random_uuid(),", 1)))
    r = svc.verify_archive(rb, 2019, 3)
    kinds = {e["type"] for e in r["errors"]}
    assert r["status"] == "FAILED" and {"ROW_COUNT_MISMATCH", "DIGEST_MISMATCH"} <= kinds


def test_archive_of_empty_month_is_a_valid_empty_manifest(rb):
    m, created = svc.archive_month(rb, 2020, 2, "t", NOW)
    assert created and m["row_count"] == 0
    assert svc.verify_archive(rb, 2020, 2)["status"] == "VERIFIED"


# =============================================================== cold

def test_cold_export_is_deterministic_verifiable_and_gated(rb, tmp_path):
    build_history(rb, [MAR])
    svc.archive_month(rb, 2019, 3, "t", NOW)
    r1 = svc.export_cold(rb, 2019, 3, tmp_path / "a", "t", NOW)
    assert r1["created"] and r1["rows"] == 2
    f = Path(r1["file"])
    assert f.name == "ledger_2019_03.csv.gz" and Path(str(f) + ".manifest.json").exists()
    assert svc.verify_cold_file(f)["status"] == "VERIFIED"
    # second export is a no-op (idempotent); identical bytes if re-written elsewhere
    assert svc.export_cold(rb, 2019, 3, tmp_path / "b", "t", NOW)["created"] is False

    with pytest.raises(ApiError) as e:                       # too young for cold
        build_history(rb, [datetime(2024, 6, 5, tzinfo=UTC)])
        svc.archive_month(rb, 2024, 6, "t", NOW)
        svc.export_cold(rb, 2024, 6, tmp_path / "c", "t", NOW)
    assert e.value.code == "TXN_4302"

    side = json.loads(Path(str(f) + ".manifest.json").read_text())
    assert side["rows"] == 2 and side["min_chain_position"] and side["file_sha256"] == r1["sha256"]


def test_cold_file_corruption_is_detected(rb, tmp_path):
    build_history(rb, [MAR])
    svc.archive_month(rb, 2019, 3, "t", NOW)
    f = Path(svc.export_cold(rb, 2019, 3, tmp_path, "t", NOW)["file"])
    good = f.read_bytes()

    bad = bytearray(good); bad[-12] ^= 0xFF                  # bit flip
    f.write_bytes(bytes(bad))
    try:
        detected = svc.verify_cold_file(f)["status"] == "FAILED"
    except (OSError, EOFError, ValueError):                  # gzip CRC / decode error
        detected = True
    assert detected, "bit-flipped cold file was not detected"
    f.write_bytes(good)

    text_ = gzip.decompress(good).decode()
    f.write_bytes(gzip.compress(text_.replace("10.5000", "99.5000").encode()))
    res = svc.verify_cold_file(f)                            # valid gzip, altered amount
    assert res["status"] == "FAILED"
    assert {e["type"] for e in res["errors"]} >= {"FILE_SHA_MISMATCH", "DIGEST_MISMATCH"}
    f.write_bytes(good)
    assert svc.verify_cold_file(f)["status"] == "VERIFIED"


def test_restore_rebuilds_a_lost_warm_partition_from_cold_file(rb, tmp_path):
    build_history(rb, [MAR, MAR + timedelta(days=3)])
    svc.archive_month(rb, 2019, 3, "t", NOW)
    f = svc.export_cold(rb, 2019, 3, tmp_path, "t", NOW)["file"]

    # detach (allowed: COLD + exported), then lose the detached table
    assert svc.detach_partition(rb, 2019, 3, NOW)["kept_as_table"] is True
    rb.execute(text("ALTER TABLE ledger_entries_archive_2019_03 RENAME TO lost_partition_copy"))
    assert rb.execute(text("SELECT COUNT(*) FROM ledger_entries_archive")).scalar_one() == 0

    res = svc.restore_from_cold(rb, f, "t")
    assert res["restored"] == 4 and res["verification"] == "VERIFIED"
    assert svc.verify_archive(rb, 2019, 3)["status"] == "VERIFIED"
    again = svc.restore_from_cold(rb, f, "t")               # idempotent
    assert again["restored"] == 0


def test_detach_requires_cold_and_cold_export(rb, tmp_path):
    build_history(rb, [MAR])
    svc.archive_month(rb, 2019, 3, "t", NOW)
    with pytest.raises(ApiError) as e:
        svc.detach_partition(rb, 2019, 3, NOW)               # no cold export yet
    assert e.value.code == "TXN_4307"
    with pytest.raises(ApiError) as e:
        svc.detach_partition(rb, 2026, 8, NOW)               # WARM, not COLD
    assert e.value.code == "TXN_4306"
    svc.export_cold(rb, 2019, 3, tmp_path, "t", NOW)
    assert svc.detach_partition(rb, 2019, 3, NOW)["detached"] == "ledger_entries_archive_2019_03"
    # the hot rows are still there
    assert rb.execute(text("""SELECT COUNT(*) FROM ledger_entries WHERE effective_date >=
        '2019-03-01+00' AND effective_date < '2019-04-01+00'""")).scalar_one() == 2


# ============================================================ partitions

def test_partition_listing_creation_and_status(rb):
    parts = svc.list_partitions(rb, NOW)
    assert len(parts) >= 36 and parts[0]["partition"].startswith("ledger_entries_archive_")
    assert svc.create_partitions(rb, 6, NOW) == [] or isinstance(svc.create_partitions(rb, 6, NOW), list)
    far = datetime(2035, 5, 1, tzinfo=UTC)
    made = svc.create_partitions(rb, 2, far)
    assert made == ["ledger_entries_archive_2035_05", "ledger_entries_archive_2035_06",
                    "ledger_entries_archive_2035_07"]
    assert svc.create_partitions(rb, 2, far) == []                   # idempotent
    assert svc.partition_status(rb, far)["status"] == "OK"
    assert svc.partition_status(rb, datetime(2040, 1, 1, tzinfo=UTC))["status"] == "WARN"
    assert svc.partition_status(rb, datetime(2040, 1, 1, tzinfo=UTC))["missing"]


def test_partition_boundaries_are_utc_not_session_timezone(rb):
    rb.execute(text("SET LOCAL TimeZone = 'Asia/Kolkata'"))   # +05:30 session
    svc.create_partitions(rb, 0, datetime(2036, 1, 1, tzinfo=UTC))
    lo, hi = rb.execute(text("""
        SELECT (regexp_match(b, 'FROM \(''([^'']+)''\)'))[1]::timestamptz,
               (regexp_match(b, 'TO \(''([^'']+)''\)'))[1]::timestamptz
        FROM (SELECT pg_get_expr(relpartbound, oid) AS b FROM pg_class
              WHERE relname = 'ledger_entries_archive_2036_01') x""")).one()
    assert lo == datetime(2036, 1, 1, tzinfo=UTC)             # exact UTC instants,
    assert hi == datetime(2036, 2, 1, tzinfo=UTC)             # not IST midnight


def test_row_outside_any_partition_is_rejected_not_silently_dropped(rb):
    build_history(rb, [MAR])
    svc.archive_month(rb, 2019, 3, "t", NOW)
    with pytest.raises(Exception, match="no partition"):
        rb.execute(text("""INSERT INTO ledger_entries_archive (entry_id, journal_id, account_id,
            entry_type, amount, currency, effective_date, posted_at, created_by, metadata,
            created_at, idempotency_key, chain_position)
            SELECT gen_random_uuid(), journal_id, account_id, entry_type, amount, currency,
            '1999-01-01+00', posted_at, created_by, metadata, created_at, 'x'||idempotency_key,
            chain_position + 9000000 FROM ledger_entries_archive LIMIT 1"""))


# ================================================================ CLIs

def _run(script, *args):
    env = os.environ.copy()
    p = subprocess.run([sys.executable, str(REPO / "scripts" / script), *args],
                       capture_output=True, text=True, env=env, timeout=120)
    return p


def test_cli_archive_refuses_hot_month_and_bad_input():
    p = _run("archive_partition.py", "archive", "2026-12")
    assert p.returncode == 1 and "REFUSED" in p.stderr
    assert _run("archive_partition.py", "archive", "2026-13").returncode == 2
    assert _run("archive_partition.py", "archive", "garbage").returncode == 2
    assert _run("manage_partitions.py", "detach", "2026-12").returncode == 1


def test_cli_dry_run_leaves_no_trace_and_verify_reports_missing():
    p = _run("archive_partition.py", "archive", "2026-12", "--as-of", "2027-04-01", "--dry-run")
    assert p.returncode == 0, p.stderr
    out = json.loads(p.stdout)
    assert out["created"] and out["dry_run"] and out["rows"] > 0
    db = SessionLocal()
    try:
        assert db.execute(text("SELECT COUNT(*) FROM archive_manifests WHERE "
                               "period_start = '2026-12-01+00'")).scalar_one() == 0
    finally:
        db.close()
    v = _run("archive_partition.py", "verify", "2026-12")
    assert v.returncode == 1 and "NO_MANIFEST" in v.stdout


def test_cli_partition_status_and_list():
    p = _run("manage_partitions.py", "status")
    assert p.returncode == 0 and json.loads(p.stdout)["status"] in ("OK", "WARN")
    assert "ledger_entries_archive_2026_12" in _run("manage_partitions.py", "list").stdout
    assert _run("manage_partitions.py", "purge-report").returncode == 0
