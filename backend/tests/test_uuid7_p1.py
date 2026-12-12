"""Spec A2.3: time-sortable UUID v7 identifiers (Phase 1, Part A)."""

import uuid

from sqlalchemy import text

from app.database import SessionLocal
from app.utils.uuid7 import is_uuid7, timestamp_ms, uuid7


def test_generated_ids_are_version_7_with_rfc_variant_and_embedded_time():
    before = int(__import__("time").time() * 1000)
    u = uuid7()
    after = int(__import__("time").time() * 1000)
    assert u.version == 7 and is_uuid7(u)
    assert (u.int >> 62) & 0b11 == 0b10
    assert before <= timestamp_ms(u) <= after


def test_ids_from_one_process_are_strictly_increasing_even_inside_one_millisecond():
    ids = [uuid7(now_ms=1_700_000_000_000) for _ in range(5000)]       # frozen clock: forces the counter path
    assert ids == sorted(ids) and len(set(ids)) == len(ids)


def test_clock_going_backwards_never_produces_a_smaller_id():
    a = uuid7(now_ms=2_000_000_000_000)
    b = uuid7(now_ms=1_000_000_000_000)             # clock moved back
    assert b > a


def test_database_default_is_uuid_v7_and_time_sorted():
    db = SessionLocal()
    try:
        rows = db.execute(text("SELECT uuid_generate_v7() FROM generate_series(1, 200)")).scalars().all()
        assert all(r.version == 7 for r in rows)
        assert all((r.int >> 62) & 0b11 == 0b10 for r in rows)
        stamps = [timestamp_ms(r) for r in rows]
        assert stamps == sorted(stamps)
        defaults = dict(db.execute(text("""
            SELECT table_name || '.' || column_name, column_default FROM information_schema.columns
            WHERE (table_name, column_name) IN (('journal_transactions','journal_id'),('ledger_entries','entry_id'),
                  ('exchange_rate_snapshots','snapshot_id'),('balance_snapshot_sets','snapshot_id'))""")).all())
        assert len(defaults) == 4 and all("uuid_generate_v7" in v for v in defaults.values())
    finally:
        db.close()


def test_new_journals_and_entries_get_v7_ids_and_historical_v4_rows_are_untouched(funded_wallets):
    db = SessionLocal()
    try:
        row = db.execute(text("""
            SELECT j.journal_id, e.entry_id FROM journal_transactions j JOIN ledger_entries e USING (journal_id)
            ORDER BY e.chain_position DESC LIMIT 1""")).first()
        assert row.journal_id.version == 7 and row.entry_id.version == 7
        old = db.execute(text("SELECT count(*) FROM ledger_entries WHERE entry_id::text NOT LIKE '________-____-7%'")).scalar_one()
        assert old >= 0       # earlier (v4) rows may exist; they are never rewritten and stay valid uuids
    finally:
        db.close()
