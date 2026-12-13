"""P1 Step 2 Stage 2: migration 021, the derived view ledger_entries_with_status (read-only by use, not by PostgreSQL: see ADR-008).

Everything that touches data is read-only against the live tables. The migration/rollback tests run
inside ONE transaction against a throwaway schema and always ROLLBACK, so nothing persists.
"""

import re
from pathlib import Path

import pytest
from sqlalchemy import text

from src.database import SessionLocal
from src.services.audit_service import verify_chain
from tests.integration.test_refunds import pay, refund
from tests.integration.test_transaction_types import ADMIN, tx

_here = Path(__file__).resolve()
ROOT = next(p for p in _here.parents if (p / "migrations").is_dir())
MIGRATION = ROOT / "migrations" / "021_ledger_entries_with_status_view.sql"


def _statuses(journal_id):
    db = SessionLocal()
    try:
        return [r[0] for r in db.execute(text(
            "SELECT status FROM ledger_entries_with_status WHERE journal_id = :j"),
            {"j": journal_id})]
    finally:
        db.close()


def _journal_status(journal_id):
    db = SessionLocal()
    try:
        return db.execute(text("SELECT status FROM journal_transactions WHERE journal_id = :j"),
                          {"j": journal_id}).scalar_one()
    finally:
        db.close()


def _entry_fingerprint(journal_id):
    db = SessionLocal()
    try:
        return db.execute(text(
            "SELECT entry_id, hash, previous_hash, chain_position FROM ledger_entries "
            "WHERE journal_id = :j ORDER BY chain_position"), {"j": journal_id}).all()
    finally:
        db.close()


# ---------------------------------------------------------------- 1. ordinary posted entries
def test_ordinary_posted_entries_show_posted(client, wallet_factory):
    _, _, original = pay(client, wallet_factory)
    st = _statuses(original)
    assert len(st) >= 2 and set(st) == {"POSTED"}


# ---------------------------------------------------------------- 2. fully reversed journal
def test_entries_of_reversed_journal_show_reversed(client, wallet_factory):
    _, _, original = pay(client, wallet_factory)
    before = _entry_fingerprint(original)
    r = tx(client, ADMIN, "REVERSAL", {"original_journal_id": original, "reason": "p1 stage2"})
    assert r.status_code == 201
    reversal = r.json()["journal_id"]

    assert set(_statuses(original)) == {"REVERSED"}
    # the reversal journal's own entries are POSTED (a reversal cannot be reversed)
    rev_st = _statuses(reversal)
    assert rev_st and set(rev_st) == {"POSTED"}
    # nothing was written to the original: journal status, entries, hashes, chain positions
    assert _journal_status(original) == "POSTED"
    assert _entry_fingerprint(original) == before


# ---------------------------------------------------------------- 3. partial refund / full refund
def test_partial_refund_does_not_mark_original_reversed(client, wallet_factory):
    _, _, original = pay(client, wallet_factory)
    r = refund(client, original, "500")
    assert r.status_code == 201
    assert set(_statuses(original)) == {"POSTED"}
    assert set(_statuses(r.json()["journal_id"])) == {"POSTED"}
    assert _journal_status(original) == "POSTED"


def test_full_refund_is_not_a_reversal(client, wallet_factory):
    """A REFUND_FULL returns the money but is not a REVERSAL journal, so the original stays POSTED."""
    _, _, original = pay(client, wallet_factory)
    r = refund(client, original)
    assert r.status_code == 201
    assert set(_statuses(original)) == {"POSTED"}


# ---------------------------------------------------------------- 4. unrelated journals
def test_unrelated_journals_unchanged_by_a_reversal(client, wallet_factory):
    _, _, other = pay(client, wallet_factory)
    _, _, original = pay(client, wallet_factory)
    other_before = _entry_fingerprint(other)
    assert tx(client, ADMIN, "REVERSAL",
              {"original_journal_id": original, "reason": "p1 stage2"}).status_code == 201
    assert set(_statuses(original)) == {"REVERSED"}
    assert set(_statuses(other)) == {"POSTED"}
    assert _entry_fingerprint(other) == other_before


# ---------------------------------------------------------------- view contract
def test_view_has_same_rows_and_values_as_the_table_plus_status():
    db = SessionLocal()
    try:
        counts = db.execute(text(
            "SELECT (SELECT count(*) FROM ledger_entries), "
            "       (SELECT count(*) FROM ledger_entries_with_status)")).one()
        assert counts[0] == counts[1]
        differing = db.execute(text("""
            SELECT count(*) FROM ledger_entries le
            JOIN ledger_entries_with_status v USING (entry_id)
            WHERE (le.hash, le.previous_hash, le.chain_position, le.amount, le.journal_id, le.account_id)
                  IS DISTINCT FROM (v.hash, v.previous_hash, v.chain_position, v.amount, v.journal_id, v.account_id)
        """)).scalar_one()
        assert differing == 0
        bad = db.execute(text(
            "SELECT count(*) FROM ledger_entries_with_status WHERE status NOT IN ('POSTED','REVERSED')")
        ).scalar_one()
        assert bad == 0
    finally:
        db.close()


def test_reversed_status_matches_is_reversed_rule_for_every_journal():
    """Cross-check against the independent definition used by the application guards."""
    db = SessionLocal()
    try:
        mismatches = db.execute(text("""
            SELECT count(*) FROM (
              SELECT DISTINCT v.journal_id, v.status,
                     EXISTS (SELECT 1 FROM journal_transactions r
                             WHERE r.reference_id = v.journal_id AND r.transaction_type = 'REVERSAL'
                               AND r.status = 'POSTED') AS rev
              FROM ledger_entries_with_status v) t
            WHERE (status = 'REVERSED') <> rev
        """)).scalar_one()
        assert mismatches == 0
        # every journal has one consistent status for all of its entries
        split = db.execute(text("""
            SELECT count(*) FROM (SELECT journal_id FROM ledger_entries_with_status
                                  GROUP BY journal_id HAVING count(DISTINCT status) > 1) s""")).scalar_one()
        assert split == 0
    finally:
        db.close()


def test_view_is_auto_updatable_so_immutability_comes_from_the_base_table_triggers():
    """The view is NOT read-only to PostgreSQL: it is auto-updatable/insertable and writes are rewritten
    onto ledger_entries. UPDATE/DELETE fail ONLY because ledger_entries' BEFORE row triggers fire.
    (ADR-008, Stage 2 review.) Each attempt is rolled back."""
    db = SessionLocal()
    try:
        meta = db.execute(text(
            "SELECT is_updatable, is_insertable_into FROM information_schema.views "
            "WHERE table_schema = 'public' AND table_name = 'ledger_entries_with_status'")).one()
        assert tuple(meta) == ("YES", "YES")

        trg = {r[0]: r[1] for r in db.execute(text(
            "SELECT tgname, tgenabled FROM pg_trigger WHERE tgrelid = 'ledger_entries'::regclass "
            "AND tgname IN ('prevent_ledger_update', 'prevent_ledger_delete')"))}
        assert trg == {"prevent_ledger_update": "O", "prevent_ledger_delete": "O"}   # enabled
        on_view = db.execute(text(
            "SELECT count(*) FROM pg_trigger WHERE tgrelid = 'ledger_entries_with_status'::regclass")
        ).scalar_one()
        assert on_view == 0                    # the view has no triggers of its own

        entry_id = db.execute(text("SELECT entry_id FROM ledger_entries LIMIT 1")).scalar_one()
        before = db.execute(text("SELECT count(*), md5(string_agg(hash, '' ORDER BY chain_position)) "
                                 "FROM ledger_entries")).one()
        for stmt in ("UPDATE ledger_entries_with_status SET narrative = 'x' WHERE entry_id = :e",
                     "DELETE FROM ledger_entries_with_status WHERE entry_id = :e"):
            with pytest.raises(Exception) as exc:
                db.execute(text(stmt), {"e": entry_id})
            assert "Ledger entries are immutable" in str(exc.value), stmt   # the trigger, not something else
            db.rollback()
        with pytest.raises(Exception) as exc:                                # PostgreSQL itself
            db.execute(text("UPDATE ledger_entries_with_status SET status = 'X' WHERE entry_id = :e"),
                       {"e": entry_id})
        assert "status" in str(exc.value) and "Ledger entries are immutable" not in str(exc.value)
        db.rollback()
        after = db.execute(text("SELECT count(*), md5(string_agg(hash, '' ORDER BY chain_position)) "
                                "FROM ledger_entries")).one()
        assert tuple(after) == tuple(before)
    finally:
        db.rollback()
        db.close()


# ---------------------------------------------------------------- 5. hash chain
def test_hash_chain_verifies_after_reversals_and_view_exist(client, wallet_factory):
    _, _, original = pay(client, wallet_factory)
    assert tx(client, ADMIN, "REVERSAL",
              {"original_journal_id": original, "reason": "p1 stage2"}).status_code == 201
    db = SessionLocal()
    try:
        # verify only a recent slice's worth of work is not possible by journal, so verify the
        # whole chain (read-only, streaming) as the production script does.
        result = verify_chain(db)
        assert result["status"] == "VERIFIED", result
    finally:
        db.close()


# ---------------------------------------------------------------- 6/7. migration idempotency + rollback
def _rollback_sql():
    m = re.search(r"^-- Rollback[^:]*:\s*(DROP VIEW IF EXISTS \w+;)", MIGRATION.read_text(encoding="utf-8"),
                  re.M)
    assert m, "migration 021 must document a DROP VIEW rollback"
    return m.group(1)


def _scratch(conn):
    """Throwaway schema with a copy of one reversed pair and one unrelated journal. Rolled back by caller."""
    conn.exec_driver_sql("CREATE SCHEMA scratch_p1_s2")
    conn.exec_driver_sql("SET LOCAL search_path TO scratch_p1_s2")
    conn.exec_driver_sql("CREATE TABLE journal_transactions "
                         "(LIKE public.journal_transactions INCLUDING DEFAULTS)")
    conn.exec_driver_sql("CREATE TABLE ledger_entries (LIKE public.ledger_entries INCLUDING DEFAULTS)")
    conn.exec_driver_sql("""
        INSERT INTO journal_transactions
        SELECT * FROM public.journal_transactions j
        WHERE j.journal_id IN (
              SELECT r.journal_id FROM public.journal_transactions r
              WHERE r.transaction_type = 'REVERSAL' AND r.status = 'POSTED' ORDER BY r.created_at LIMIT 1)
           OR j.journal_id IN (
              SELECT r.reference_id FROM public.journal_transactions r
              WHERE r.transaction_type = 'REVERSAL' AND r.status = 'POSTED' ORDER BY r.created_at LIMIT 1)
           OR j.journal_id IN (
              SELECT j2.journal_id FROM public.journal_transactions j2
              WHERE j2.transaction_type NOT IN ('REVERSAL')
                AND NOT EXISTS (SELECT 1 FROM public.journal_transactions x
                                WHERE x.reference_id = j2.journal_id)
                AND EXISTS (SELECT 1 FROM public.ledger_entries e WHERE e.journal_id = j2.journal_id)
              ORDER BY j2.created_at LIMIT 1)
    """)
    conn.exec_driver_sql("INSERT INTO ledger_entries SELECT * FROM public.ledger_entries "
                         "WHERE journal_id IN (SELECT journal_id FROM journal_transactions)")


def _fingerprint(conn):
    return conn.exec_driver_sql(
        "SELECT count(*), md5(string_agg(hash || ':' || chain_position, ',' ORDER BY chain_position)) "
        "FROM ledger_entries").one()


def test_migration_is_idempotent_and_rollback_works_on_scratch_schema():
    sql = MIGRATION.read_text(encoding="utf-8")
    db = SessionLocal()
    conn = db.connection()
    try:
        _scratch(conn)
        n_journals = conn.exec_driver_sql("SELECT count(*) FROM journal_transactions").scalar()
        assert n_journals >= 2, "scratch copy needs real reversed/unrelated journals"
        before = _fingerprint(conn)

        conn.exec_driver_sql(sql)          # apply
        conn.exec_driver_sql(sql)          # apply again: must be a no-op, not an error
        assert conn.exec_driver_sql(
            "SELECT count(*) FROM pg_views WHERE schemaname = 'scratch_p1_s2' "
            "AND viewname = 'ledger_entries_with_status'").scalar() == 1
        kinds = {r[0] for r in conn.exec_driver_sql(
            "SELECT DISTINCT status FROM ledger_entries_with_status")}
        assert kinds == {"POSTED", "REVERSED"}
        assert _fingerprint(conn) == before        # applying changed no ledger data

        conn.exec_driver_sql(_rollback_sql())      # documented rollback
        assert conn.exec_driver_sql(
            "SELECT count(*) FROM pg_views WHERE schemaname = 'scratch_p1_s2'").scalar() == 0
        assert _fingerprint(conn) == before        # rollback changed no ledger data
        conn.exec_driver_sql(sql)                  # and it re-applies cleanly
    finally:
        db.rollback()                              # nothing from the scratch schema persists
        db.close()
    check = SessionLocal()
    try:
        assert check.execute(text(
            "SELECT count(*) FROM pg_namespace WHERE nspname = 'scratch_p1_s2'")).scalar_one() == 0
        assert check.execute(text(
            "SELECT count(*) FROM pg_views WHERE schemaname = 'public' "
            "AND viewname = 'ledger_entries_with_status'")).scalar_one() == 1
    finally:
        check.close()


def test_migration_adds_no_index_and_makes_no_dml():
    body = "\n".join(l for l in MIGRATION.read_text(encoding="utf-8").splitlines()
                     if not l.lstrip().startswith("--"))
    assert not re.search(r"\b(create\s+(unique\s+)?index|insert\s|update\s|delete\s|truncate|alter\s+table)\b",
                         body, re.I)
    assert not re.search(r"disable\s+trigger", body, re.I)


def test_recorded_in_schema_migrations_with_matching_checksum():
    import hashlib
    db = SessionLocal()
    try:
        row = db.execute(text("SELECT checksum FROM schema_migrations WHERE filename = :f"),
                         {"f": MIGRATION.name}).scalar_one()
        assert row == hashlib.sha256(MIGRATION.read_bytes()).hexdigest()
    finally:
        db.close()
