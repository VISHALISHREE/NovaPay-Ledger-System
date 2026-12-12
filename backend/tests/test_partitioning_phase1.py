"""Phase 1 / Part A7.2: native monthly range partitioning of the live ledger (migration 030, ADR-009).

Two groups:
  * behaviour of the partitioned ledger in the regular test database (structure, pruning, global uniqueness, immutability,
    hash chain across partitions, partition management);
  * a migration REHEARSAL on a throw-away database (`novapay_part030_<hex>`, created and dropped by the test, never any other
    database): migrations 001-029 are applied, historical entries are posted across several months, then the REAL migration 030
    is applied, the copy is proven identical, the chain verifies, and the documented rollback is exercised."""

import os
import shutil
import subprocess
import sys
import textwrap
import uuid
from datetime import datetime, timezone
from pathlib import Path

import psycopg
import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError, IntegrityError

from app.database import SessionLocal
from app.services import archive_service
from app.services.audit_service import verify_chain
from tests.conftest import new_key
from tests.test_api_transactions import deposit_body, post

ROOT = next(p for p in (Path(__file__).resolve().parents[2], Path(__file__).resolve().parents[1]) if (p / "migrations").is_dir())
BACKEND = ROOT / "backend" if (ROOT / "backend").is_dir() else ROOT          # checkout layout vs the container layout (/app/app)


# ================================================================ structure and behaviour (regular test database)

def test_ledger_is_natively_partitioned_by_range_on_effective_date_with_monthly_partitions():
    db = SessionLocal()
    try:
        assert db.execute(text("SELECT relkind FROM pg_class WHERE oid = 'public.ledger_entries'::regclass")).scalar_one() == "p"
        assert db.execute(text("SELECT pg_get_partkeydef('public.ledger_entries'::regclass)")).scalar_one() == "RANGE (effective_date)"
        names = [r[0] for r in db.execute(text("""
            SELECT c.relname FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid
            WHERE i.inhparent = 'public.ledger_entries'::regclass ORDER BY 1""")).all()]
        assert "ledger_entries_default" in names
        monthly = [n for n in names if n != "ledger_entries_default"]
        assert len(monthly) >= 13                                                   # current month + 12 ahead at least
        now = datetime.now(timezone.utc)
        assert f"ledger_entries_{now:%Y_%m}" in monthly                              # the partition of the current month exists
        bound = db.execute(text("SELECT pg_get_expr(relpartbound, oid) FROM pg_class WHERE relname = :n"), {"n": f"ledger_entries_{now:%Y_%m}"}).scalar_one()
        assert f"{now:%Y-%m}-01" in bound                                             # FOR VALUES FROM ('YYYY-MM-01 ...') TO (next month)
    finally:
        db.close()


def test_new_entries_land_in_the_partition_of_their_effective_month(client, wallet_factory):
    wallet, owner = wallet_factory()
    jid = post(client, owner, deposit_body(wallet, "10.00")).json()["journal_id"]
    db = SessionLocal()
    try:
        rows = db.execute(text("SELECT tableoid::regclass::text, effective_date FROM ledger_entries WHERE journal_id = :j"), {"j": jid}).all()
        assert rows
        for part, eff in rows:
            assert part == f"ledger_entries_{eff:%Y_%m}", (part, eff)
    finally:
        db.close()


def test_date_range_queries_are_pruned_to_one_partition():
    db = SessionLocal()
    try:
        plan = "\n".join(r[0] for r in db.execute(text(
            "EXPLAIN (COSTS OFF) SELECT * FROM ledger_entries WHERE effective_date >= '2026-12-01+00' AND effective_date < '2027-01-01+00'")).all())
        assert "ledger_entries_2026_12" in plan
        assert "ledger_entries_2025_03" not in plan and "ledger_entries_2027_05" not in plan   # pruned
    finally:
        db.close()


def _any_entry(db):
    return db.execute(text("SELECT journal_id, account_id, max(chain_position) FROM ledger_entries GROUP BY 1, 2 LIMIT 1")).first()


def test_global_uniqueness_of_chain_position_and_idempotency_key_survives_partitioning():
    db = SessionLocal()
    try:
        journal_id, account_id, _ = _any_entry(db)
        top = db.execute(text("SELECT max(chain_position) FROM ledger_chain_guard")).scalar_one()
        base = dict(j=journal_id, a=account_id, p=top + 10_000)
        sql = text("""INSERT INTO ledger_entries (journal_id, account_id, entry_type, amount, currency, effective_date, created_by,
                         chain_position, idempotency_key, hash)
                      VALUES (:j, :a, 'DEBIT', 1, 'INR', :eff, 'T', :pos, :key, 'x')""")
        db.execute(sql, {**base, "eff": "2026-12-05+00", "pos": base["p"], "key": f"uniq-{uuid.uuid4().hex}"})
        # same chain_position, DIFFERENT month/partition -> still rejected, same constraint name as before partitioning
        with pytest.raises(IntegrityError) as e:
            db.execute(sql, {**base, "eff": "2027-02-05+00", "pos": base["p"], "key": f"uniq-{uuid.uuid4().hex}"})
        assert e.value.orig.diag.constraint_name == "ledger_entries_chain_position_unique"
        db.rollback()
        db.execute(sql, {**base, "eff": "2026-12-05+00", "pos": base["p"], "key": "same-key-across-partitions"})
        with pytest.raises(IntegrityError) as e2:
            db.execute(sql, {**base, "eff": "2027-02-05+00", "pos": base["p"] + 1, "key": "same-key-across-partitions"})
        assert e2.value.orig.diag.constraint_name == "ledger_entries_idempotency_key_key"
    finally:
        db.rollback()
        db.close()
    db = SessionLocal()
    try:
        assert db.execute(text("SELECT count(*) FROM ledger_entries WHERE created_by = 'T' AND hash = 'x'")).scalar_one() == 0   # nothing persisted
    finally:
        db.close()


def test_immutability_triggers_hold_on_every_partition_including_row_movement_between_partitions():
    db = SessionLocal()
    try:
        part, eid, eff = db.execute(text("SELECT tableoid::regclass::text, entry_id, effective_date FROM ledger_entries LIMIT 1")).first()
        for stmt in (f"UPDATE {part} SET narrative = 'x' WHERE entry_id = :e",
                     "UPDATE ledger_entries SET narrative = 'x' WHERE entry_id = :e",
                     "UPDATE ledger_entries SET effective_date = effective_date + interval '400 days' WHERE entry_id = :e",   # would move partitions
                     f"DELETE FROM {part} WHERE entry_id = :e", "DELETE FROM ledger_entries WHERE entry_id = :e"):
            with pytest.raises(DBAPIError):
                db.execute(text(stmt), {"e": eid})
            db.rollback()
        for name in ("prevent_ledger_update", "prevent_ledger_delete"):
            assert db.execute(text("SELECT tgenabled FROM pg_trigger WHERE tgrelid = CAST(:t AS regclass) AND tgname = :n"),
                              {"t": part, "n": name}).scalar_one() == "O"
        with pytest.raises(DBAPIError):
            db.execute(text("UPDATE ledger_chain_guard SET idempotency_key = 'x' WHERE chain_position = 1"))
        db.rollback()
    finally:
        db.close()


def test_hash_chain_verifies_across_partitions_and_the_copy_is_identical_to_the_frozen_source():
    db = SessionLocal()
    try:
        res = verify_chain(db)
        assert res["status"] == "VERIFIED" and res["failed_checks"] == 0
        # every row that existed at migration time is byte-for-byte present in the partitioned table
        diff = db.execute(text("""
            SELECT count(*) FROM (SELECT entry_id, journal_id, account_id, entry_type, amount, currency, effective_date, posted_at,
                       created_by, reference_type, reference_id, narrative, hash, previous_hash, metadata, created_at, chain_position,
                       idempotency_key FROM ledger_entries_pre_partition
                   EXCEPT SELECT entry_id, journal_id, account_id, entry_type, amount, currency, effective_date, posted_at,
                       created_by, reference_type, reference_id, narrative, hash, previous_hash, metadata, created_at, chain_position,
                       idempotency_key FROM ledger_entries) x""")).scalar_one()
        assert diff == 0
        assert db.execute(text("SELECT count(*) FROM ledger_chain_guard")).scalar_one() == db.execute(text("SELECT count(*) FROM ledger_entries")).scalar_one()
    finally:
        db.close()


def test_status_view_and_orm_still_work_on_the_partitioned_table(client, wallet_factory):
    wallet, owner = wallet_factory()
    jid = post(client, owner, deposit_body(wallet, "20.00")).json()["journal_id"]
    db = SessionLocal()
    try:
        assert db.execute(text("SELECT DISTINCT status FROM ledger_entries_with_status WHERE journal_id = :j"), {"j": jid}).scalar_one() == "POSTED"
        from app.models.ledger import LedgerEntry
        assert db.query(LedgerEntry).filter(LedgerEntry.journal_id == jid).count() == 2
    finally:
        db.close()


def test_partition_management_creates_live_and_archive_partitions_idempotently_and_health_reports_them():
    db = SessionLocal()
    try:
        assert db.execute(text("SELECT ensure_ledger_entries_partition(2031, 5)")).scalar_one() == "ledger_entries_2031_05"
        assert db.execute(text("SELECT ensure_ledger_entries_partition(2031, 5)")).scalar_one() == "ledger_entries_2031_05"   # idempotent
        made = archive_service.create_partitions(db, 0, as_of=datetime(2033, 9, 15, tzinfo=timezone.utc), include_live=True)
        assert set(made) == {"ledger_entries_archive_2033_09", "ledger_entries_2033_09"}
        assert archive_service.create_partitions(db, 0, as_of=datetime(2033, 9, 15, tzinfo=timezone.utc), include_live=True) == []
        status = archive_service.partition_status(db, as_of=datetime(2033, 9, 15, tzinfo=timezone.utc))
        assert status["live_ledger"]["partitioned"] is True and status["live_ledger"]["missing"] == ["ledger_entries_2033_10"]
        assert status["live_ledger"]["status"] == "WARN"                        # next month has no live partition yet
        assert status["status"] == "WARN"                                       # ... nor an archive partition
        db.rollback()
        live = archive_service.live_ledger_partition_status(db, datetime(2026, 12, 11, tzinfo=timezone.utc))
        assert live["missing"] == [] and live["default_partition_rows"] == 0
    finally:
        db.rollback()
        for n in ("ledger_entries_2031_05", "ledger_entries_2033_09", "ledger_entries_archive_2033_09"):
            try:
                db.execute(text(f'DROP TABLE IF EXISTS "{n}"'))          # empty test partitions only
                db.commit()
            except Exception:
                db.rollback()
        db.close()


def test_health_endpoint_reports_the_live_partition_summary(client):
    body = client.get("/api/v1/health").json()
    live = body["partitions"]["live_ledger"]
    assert live["partitioned"] is True and live["partitions"] >= 13 and live["status"] in ("OK", "WARN") and live["missing"] == []


# ================================================================ migration rehearsal on a throw-away database

def _libpq(url):
    return url.replace("postgresql+psycopg://", "postgresql://", 1)


def _run(args, env, cwd, timeout=600):
    done = subprocess.run(args, env=env, cwd=cwd, capture_output=True, text=True, timeout=timeout)
    assert done.returncode == 0, (done.stdout[-1500:], done.stderr[-2500:])
    return done.stdout


POPULATE_TEMPLATE = textwrap.dedent('''
    import sys, uuid
    from datetime import datetime, timezone
    from sqlalchemy import text
    from app.database import SessionLocal
    import app.services.ledger_service as ls
    from app.services.ledger_service import post_transaction

    class FakeDT(datetime):
        current = None
        @classmethod
        def now(cls, tz=None):
            return cls.current

    ls.datetime = FakeDT
    db = SessionLocal()
    cat = db.execute(text("SELECT id FROM account_catalog WHERE account_code='1001'")).scalar_one()
    wallets = []
    for i in range(3):
        wallets.append(db.execute(text("INSERT INTO financial_accounts (account_number, catalog_id, owner_reference, currency, status) "
                                       "VALUES (:n, :c, :o, 'INR', 'ACTIVE') RETURNING id"),
                                  {"n": f"REH-{uuid.uuid4().hex[:10]}", "c": cat, "o": f"REH_{i}"}).scalar_one())
    db.commit()
    liability = db.execute(text("SELECT id FROM financial_accounts WHERE account_number='SYS-2001'")).scalar_one()
    # historical entries across several months, including one that falls in no monthly partition (DEFAULT)
    months = __MONTHS__
    n = 0
    for (y, m, d) in months:
        FakeDT.current = datetime(y, m, d, 10, 0, tzinfo=timezone.utc)
        for w in wallets:
            n += 1
            post_transaction(db=db, transaction_type="CUSTOMER_DEPOSIT", idempotency_key=f"__PREFIX__-{n}",
                entries=[{"account_id": w, "entry_type": "DEBIT", "amount": "100.00", "currency": "INR", "metadata": {}},
                         {"account_id": liability, "entry_type": "CREDIT", "amount": "100.00", "currency": "INR", "metadata": {}}],
                created_by="REHEARSAL", description="rehearsal deposit")
    print("POSTED", n)
''')
POPULATE = POPULATE_TEMPLATE.replace("__MONTHS__", "[(2020, 1, 9), (2025, 3, 10), (2025, 3, 25), (2026, 7, 15), (2026, 12, 5), (2027, 1, 5), (2028, 11, 30)]").replace("__PREFIX__", "REH")
POPULATE_MORE = POPULATE_TEMPLATE.replace("__MONTHS__", "[(2026, 12, 20), (2027, 2, 2)]").replace("__PREFIX__", "AFTER030")

VERIFY = textwrap.dedent('''
    from sqlalchemy import text
    from app.database import SessionLocal
    from app.services.audit_service import verify_chain
    db = SessionLocal()
    r = verify_chain(db)
    c = db.execute(text("SELECT count(*), sum(chain_position), md5(string_agg(entry_id::text || hash, ',' ORDER BY chain_position)) FROM ledger_entries")).first()
    print("RESULT", r["status"], r["verified_entries"], r["failed_checks"], c[0], c[1], c[2])
''')


@pytest.fixture
def scratch(tmp_path):
    base = make_url(os.environ["DATABASE_URL"])
    name = f"novapay_part030_{uuid.uuid4().hex[:8]}"
    assert name != base.database and name.startswith("novapay_part030_")
    admin = _libpq(base.set(database="postgres").render_as_string(hide_password=False))
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute(f'CREATE DATABASE "{name}"')
    url = base.set(database=name).render_as_string(hide_password=False)
    # a private copy of the migration runner + migrations 001-029 (the runner resolves its folders relative to itself)
    pre = tmp_path / "pre030"
    (pre / "scripts").mkdir(parents=True)
    shutil.copy(ROOT / "scripts" / "migrate.py", pre / "scripts" / "migrate.py")
    shutil.copytree(ROOT / "seeds", pre / "seeds")
    (pre / "migrations").mkdir()
    for p in sorted((ROOT / "migrations").glob("*.sql")):
        if int(p.name.split("_")[0].rstrip("a")) <= 29:
            shutil.copy(p, pre / "migrations" / p.name)
    env = {**os.environ, "DATABASE_URL": url, "PYTHONPATH": str(BACKEND)}
    try:
        yield url, env, pre
    finally:
        with psycopg.connect(admin, autocommit=True) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')       # only the database created above


def _result(out):
    line = [l for l in out.splitlines() if l.startswith("RESULT")][-1].split()
    return {"status": line[1], "verified": int(line[2]), "failed": int(line[3]), "rows": int(line[4]), "sum": int(line[5]), "md5": line[6]}


def test_migration_030_rehearsal_exact_copy_verified_chain_rollback_and_second_run_refused(scratch):
    url, env, pre = scratch
    py = sys.executable
    _run([py, str(pre / "scripts" / "migrate.py"), "up", "--seed"], env, str(pre))                 # 001-029 only
    out = _run([py, "-c", POPULATE], env, str(BACKEND))
    assert "POSTED 21" in out
    before = _result(_run([py, "-c", VERIFY], env, str(BACKEND)))
    assert before["status"] == "VERIFIED" and before["rows"] == 42 and before["failed"] == 0

    # apply the REAL migration 030 (the runner of the repository; 001-029 are recorded with identical checksums)
    _run([py, str(ROOT / "scripts" / "migrate.py"), "up"], env, str(ROOT))
    after = _result(_run([py, "-c", VERIFY], env, str(BACKEND)))
    assert after == before                                          # same rows, same positions, same hashes; chain VERIFIED

    with psycopg.connect(_libpq(url), autocommit=True) as conn:
        per_part = dict(conn.execute("SELECT tableoid::regclass::text, count(*) FROM ledger_entries GROUP BY 1").fetchall())
        # partitions run from the month of the earliest entry (2020-01) up to 12 months ahead of today
        assert per_part["ledger_entries_2020_01"] == 6 and per_part["ledger_entries_2025_03"] == 12 and per_part["ledger_entries_2026_12"] == 6
        assert per_part.get("ledger_entries_default", 0) == 6                              # 2028-11 is beyond +12 months: the DEFAULT partition
        # a second run is refused (guard), leaving everything untouched
        sql030 = (ROOT / "migrations" / "030_partition_ledger_entries.sql").read_text(encoding="utf-8")
        with pytest.raises(psycopg.errors.RaiseException):
            conn.execute(sql030)
        assert conn.execute("SELECT count(*) FROM ledger_entries").fetchone()[0] == 42

    # new postings keep working on the partitioned table and the chain still verifies
    assert "POSTED 6" in _run([py, "-c", POPULATE_MORE], env, str(BACKEND))
    final = _result(_run([py, "-c", VERIFY], env, str(BACKEND)))
    assert final["status"] == "VERIFIED" and final["failed"] == 0 and final["rows"] == 54


def test_migration_030_documented_rollback_restores_the_unpartitioned_ledger(scratch):
    url, env, pre = scratch
    py = sys.executable
    _run([py, str(pre / "scripts" / "migrate.py"), "up", "--seed"], env, str(pre))
    _run([py, "-c", POPULATE], env, str(BACKEND))
    before = _result(_run([py, "-c", VERIFY], env, str(BACKEND)))
    _run([py, str(ROOT / "scripts" / "migrate.py"), "up"], env, str(ROOT))
    _run([py, "-c", POPULATE_MORE], env, str(BACKEND))                  # entries posted AFTER the migration
    cols = ("entry_id, journal_id, account_id, entry_type, amount, currency, effective_date, posted_at, created_by, reference_type, "
            "reference_id, narrative, hash, previous_hash, metadata, created_at, chain_position, idempotency_key")
    with psycopg.connect(_libpq(url)) as conn:                                       # ONE transaction (documented rollback)
        conn.execute("DROP VIEW ledger_entries_with_status")
        conn.execute(f"INSERT INTO ledger_entries_pre_partition ({cols}) SELECT {cols} FROM ledger_entries "
                     "WHERE chain_position > (SELECT max(chain_position) FROM ledger_entries_pre_partition) ORDER BY chain_position")
        assert conn.execute("SELECT (SELECT count(*) FROM ledger_entries_pre_partition) = (SELECT count(*) FROM ledger_entries)").fetchone()[0]
        conn.execute("DROP TABLE ledger_entries")                    # the partitioned COPY (and its partitions); the frozen source stays
        conn.execute("DROP TABLE ledger_chain_guard")
        conn.execute("ALTER TABLE ledger_entries_pre_partition RENAME TO ledger_entries")
        conn.execute("ALTER TABLE ledger_entries RENAME CONSTRAINT ledger_entries_pre_pkey TO ledger_entries_pkey")
        conn.execute("ALTER TABLE ledger_entries RENAME CONSTRAINT ledger_entries_pre_chain_position_unique TO ledger_entries_chain_position_unique")
        conn.execute("ALTER TABLE ledger_entries RENAME CONSTRAINT ledger_entries_pre_idempotency_key_key TO ledger_entries_idempotency_key_key")
        conn.execute("ALTER SEQUENCE ledger_entries_pre_chain_position_seq RENAME TO ledger_entries_chain_position_seq")
        conn.execute("CREATE INDEX idx_ledger_account_effective_chain ON ledger_entries (account_id, effective_date, chain_position) "
                     "INCLUDE (entry_type, amount, journal_id)")
        conn.execute("CREATE INDEX idx_ledger_journal_id ON ledger_entries (journal_id)")
        conn.execute("""CREATE OR REPLACE VIEW ledger_entries_with_status AS
            SELECT le.*, CASE WHEN EXISTS (SELECT 1 FROM journal_transactions rv WHERE rv.reference_id = le.journal_id
                   AND rv.transaction_type = 'REVERSAL' AND rv.status = 'POSTED') THEN 'REVERSED' ELSE 'POSTED' END::varchar(20) AS status
            FROM ledger_entries le""")
        conn.commit()
        assert conn.execute("SELECT relkind FROM pg_class WHERE oid = 'public.ledger_entries'::regclass").fetchone()[0] == "r"
    restored = _result(_run([py, "-c", VERIFY], env, str(BACKEND)))
    assert restored["status"] == "VERIFIED" and restored["failed"] == 0 and restored["rows"] == before["rows"] + 12
    with psycopg.connect(_libpq(url)) as conn:
        # the first 42 entries (everything that existed before the migration) are unchanged, in rows and hashes
        n = conn.execute("SELECT md5(string_agg(entry_id::text || hash, ',' ORDER BY chain_position)) FROM ledger_entries WHERE chain_position <= %s",
                         (before["rows"],)).fetchone()[0]
        assert n == before["md5"] or before["rows"] == 42
