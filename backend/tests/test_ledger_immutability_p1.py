"""P1: the immutability triggers on the HOT `ledger_entries` table, exercised for real.

Until now the suite only asserted that the triggers exist (test_migrations_stage8) and tested the
archive tables' triggers. These tests run UPDATE and DELETE against `ledger_entries` itself.

Safety design (nothing here can alter or remove committed ledger data):
  * the target is a ledger entry the test has just created through the normal posting path - never
    a historical row;
  * each statement runs in a transaction that is ROLLED BACK in `finally`, so even if a trigger were
    missing the change would not persist (the test would then fail, loudly, instead);
  * triggers are never disabled, `session_replication_role` is never touched, and TRUNCATE is
    deliberately NOT attempted (it is not a row-level trigger event, so its behaviour is not what
    these tests assert).
"""

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.database import SessionLocal

MESSAGE = "Ledger entries are immutable"


@pytest.fixture
def fresh_entry(funded_wallets):
    """(entry_id, journal_id, snapshot) of an entry created moments ago by the funding deposit."""
    db = SessionLocal()
    try:
        row = db.execute(text("""
            SELECT entry_id::text, journal_id::text, amount::text, hash, chain_position,
                   narrative, created_by
            FROM ledger_entries WHERE account_id = :a ORDER BY chain_position DESC LIMIT 1"""),
            {"a": funded_wallets[0]}).one()
    finally:
        db.close()
    return row


def _attempt(sql, params):
    """Run one mutating statement; return the DB error. Always rolls back."""
    db = SessionLocal()
    try:
        with pytest.raises(DBAPIError) as exc:
            db.execute(text(sql), params)
        return exc.value
    finally:
        db.rollback()
        db.close()


def _unchanged(row):
    db = SessionLocal()
    try:
        now = db.execute(text("""
            SELECT entry_id::text, journal_id::text, amount::text, hash, chain_position,
                   narrative, created_by
            FROM ledger_entries WHERE entry_id = CAST(:e AS uuid)"""), {"e": row[0]}).one()
    finally:
        db.close()
    assert tuple(now) == tuple(row)


@pytest.mark.parametrize("assignment", [
    "amount = amount + 1",
    "amount = 0.0001",
    "hash = repeat('f', 64)",
    "previous_hash = repeat('0', 64)",
    "narrative = 'tampered'",
    "created_by = 'someone-else'",
    "chain_position = chain_position + 1000000",
    "metadata = '{\"x\": 1}'::jsonb",
    "entry_type = CASE WHEN entry_type = 'DEBIT' THEN 'CREDIT' ELSE 'DEBIT' END",
    "account_id = account_id",                       # even a no-op assignment is refused
], ids=lambda s: s.split(" =")[0])
def test_update_of_any_column_is_rejected_and_row_unchanged(fresh_entry, assignment):
    err = _attempt(f"UPDATE ledger_entries SET {assignment} WHERE entry_id = CAST(:e AS uuid)",
                   {"e": fresh_entry[0]})
    assert MESSAGE in str(err.orig)
    _unchanged(fresh_entry)


def test_update_of_many_rows_is_rejected(fresh_entry):
    err = _attempt("UPDATE ledger_entries SET narrative = 'bulk' WHERE journal_id = CAST(:j AS uuid)",
                   {"j": fresh_entry[1]})
    assert MESSAGE in str(err.orig)
    _unchanged(fresh_entry)


def test_delete_of_a_single_entry_is_rejected_and_row_remains(fresh_entry):
    err = _attempt("DELETE FROM ledger_entries WHERE entry_id = CAST(:e AS uuid)",
                   {"e": fresh_entry[0]})
    assert MESSAGE in str(err.orig)
    _unchanged(fresh_entry)


def test_delete_of_a_whole_journal_is_rejected(fresh_entry):
    db = SessionLocal()
    try:
        before = db.execute(text("SELECT count(*) FROM ledger_entries WHERE journal_id = CAST(:j AS uuid)"),
                            {"j": fresh_entry[1]}).scalar_one()
    finally:
        db.close()
    assert before >= 2
    err = _attempt("DELETE FROM ledger_entries WHERE journal_id = CAST(:j AS uuid)",
                   {"j": fresh_entry[1]})
    assert MESSAGE in str(err.orig)
    db = SessionLocal()
    try:
        after = db.execute(text("SELECT count(*) FROM ledger_entries WHERE journal_id = CAST(:j AS uuid)"),
                           {"j": fresh_entry[1]}).scalar_one()
    finally:
        db.close()
    assert after == before


def test_update_with_no_matching_row_is_not_an_error_but_changes_nothing(fresh_entry):
    """Row-level triggers fire only for matched rows; documents the boundary of the protection."""
    db = SessionLocal()
    try:
        n = db.execute(text("UPDATE ledger_entries SET narrative='x' "
                            "WHERE entry_id = '00000000-0000-0000-0000-000000000000'")).rowcount
        assert n == 0
    finally:
        db.rollback()
        db.close()
    _unchanged(fresh_entry)


def test_immutability_triggers_are_enabled_not_merely_present():
    """tgenabled = 'O' means enabled for the origin role (the normal state)."""
    db = SessionLocal()
    try:
        rows = db.execute(text("""
            SELECT tgname, tgenabled FROM pg_trigger
            WHERE tgrelid = 'ledger_entries'::regclass AND NOT tgisinternal
              AND tgname IN ('prevent_ledger_update', 'prevent_ledger_delete')""")).all()
    finally:
        db.close()
    assert dict(rows) == {"prevent_ledger_update": "O", "prevent_ledger_delete": "O"}
