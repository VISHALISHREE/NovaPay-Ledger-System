"""Stage 8: page-local statement SQL must equal the full-window reference, page for page."""

from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import text

from app.database import SessionLocal
from app.services import report_service as rs
from tests.test_api_transactions import deposit_body, p2p_body, post, withdraw_body


def reference_rows(db, account_id, start, end):
    acct = rs._account(db, account_id)
    normal = rs._normal_entry(acct["account_type"])
    return db.execute(text(rs._STATEMENT_SQL), {"a": account_id, "s": start, "e": end, "n": normal}
                      ).mappings().all(), normal


def assert_pages_match(db, account_id, start=None, end=None, page_size=3):
    rows, normal = reference_rows(db, account_id, start, end)
    opening = (rs._signed_sum(db, account_id, normal, start, before_start=True)[0] if start else Decimal(0))
    pages = max(1, -(-len(rows) // page_size)) + 1          # one page past the end too
    seen = []
    for p in range(1, pages + 1):
        st = rs.account_statement(db, account_id, start, end, page=p, page_size=page_size)
        seen.extend(st["entries"])
    expected = [rs._entry_json(r, opening) for r in rows]
    assert seen == expected
    return len(rows)


def test_paged_statement_equals_full_window_reference(client, wallet_factory):
    wid, owner = wallet_factory()
    other, other_owner = wallet_factory()
    for i in range(4):
        assert post(client, owner, deposit_body(wid, f"{100 + i}.50")).status_code == 201
    assert post(client, owner, withdraw_body(wid, "25.00")).status_code == 201
    assert post(client, owner, p2p_body(wid, other, "10.00")).status_code in (200, 201)
    assert post(client, other_owner, deposit_body(other, "7.25")).status_code == 201
    db = SessionLocal()
    try:
        n = assert_pages_match(db, wid)
        assert n >= 6
        assert_pages_match(db, wid, page_size=1)
        assert_pages_match(db, wid, page_size=50)
        # date-bounded window (opening balance != 0)
        first = db.execute(text("SELECT min(effective_date) FROM ledger_entries WHERE account_id=:a"),
                           {"a": wid}).scalar()
        assert_pages_match(db, wid, start=first + timedelta(microseconds=1))
        # busy shared system account (many entries, both entry types)
        sys_id = db.execute(text("SELECT id FROM financial_accounts WHERE account_number='SYS-2001'")).scalar_one()
        assert_pages_match(db, sys_id, page_size=997)
    finally:
        db.close()


def test_empty_account_and_page_beyond_end(wallet_factory):
    wid, _ = wallet_factory()
    db = SessionLocal()
    try:
        st = rs.account_statement(db, wid, page=1, page_size=10)
        assert st["entries"] == [] and st["pagination"]["total_entries"] == 0
        st = rs.account_statement(db, wid, page=5, page_size=10)
        assert st["entries"] == []
    finally:
        db.close()
