"""Stage 8: chain positions must stay gapless across rollbacks (migration 018),
gap acknowledgements must be strict, and the grant handler must lock its wallet."""

from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import text

from app.database import SessionLocal
from app.services.audit_service import verify_chain
from app.services.transactions.base import TransactionHandler
from app.services.transactions.campaigns import GrantPayload, RewardGrantHandler
from app.services.transactions.base import get_handler
from tests.test_api_transactions import deposit_body, post


def _state():
    db = SessionLocal()
    try:
        return db.execute(text(
            "SELECT s.last_position, (SELECT max(chain_position) FROM ledger_entries) "
            "FROM ledger_chain_state s WHERE s.id = 1")).one()
    finally:
        db.close()


def test_rollback_after_entry_insert_leaves_no_position_gap(client, wallet_factory, monkeypatch):
    wid, owner = wallet_factory()
    before = _state()
    assert before[0] == before[1]

    handler = get_handler("CUSTOMER_DEPOSIT")

    def boom(self, db, payload, built, journal_id):
        raise RuntimeError("simulated failure after entries were inserted")

    monkeypatch.setattr(type(handler), "finalize", boom)
    with pytest.raises(Exception):
        r = post(client, owner, deposit_body(wid))
        # If the app converts it to a 5xx instead of raising, still treat as failure.
        assert r.status_code >= 500
        raise RuntimeError("converted to 5xx")
    monkeypatch.undo()

    assert _state() == before, "rolled-back transaction must not advance positions"

    r = post(client, owner, deposit_body(wid))
    assert r.status_code in (200, 201), r.text
    after = _state()
    assert after[0] == after[1] == before[0] + 2  # exactly this deposit's two entries

    db = SessionLocal()
    try:
        assert verify_chain(db)["status"] == "VERIFIED"
    finally:
        db.close()


def test_unacknowledged_gap_still_fails_and_acknowledged_requires_exact_range():
    from app.services.audit_service import check_chain_entries

    from datetime import datetime, timezone
    from types import SimpleNamespace

    def E(pos):  # hash errors are irrelevant here; only position handling is asserted
        return SimpleNamespace(
            chain_position=pos, previous_hash=None, entry_hash="x", journal_id=uuid4(),
            account_id=1, entry_type="DEBIT", amount=Decimal("1.0000"), currency="INR",
            effective_date=datetime.now(timezone.utc), created_by="t", reference_type=None,
            reference_id=None, narrative=None, entry_metadata=None, idempotency_key=None)

    errs, *_ = check_chain_entries([E(1), E(4)])
    assert any(e["type"] == "INVALID_CHAIN_POSITION" for e in errs)
    errs, *_ = check_chain_entries([E(1), E(4)], acknowledged={(2, 2)})  # wrong range
    assert any(e["type"] == "INVALID_CHAIN_POSITION" for e in errs)
    errs, *_ = check_chain_entries([E(1), E(4)], acknowledged={(2, 3)})
    assert not any(e["type"] == "INVALID_CHAIN_POSITION" for e in errs)


def test_ack_table_is_append_only():
    db = SessionLocal()
    try:
        db.execute(text(
            "INSERT INTO chain_gap_acknowledgements (gap_start,gap_end,reason,evidence,acknowledged_by) "
            "VALUES (-5,-4,'t','{}','t')"))
        with pytest.raises(Exception):
            db.execute(text("DELETE FROM chain_gap_acknowledgements WHERE gap_start=-5"))
    finally:
        db.rollback()
        db.close()


def test_grant_handler_locks_wallet_before_chain_lock(wallet_factory):
    wid, _ = wallet_factory()
    db = SessionLocal()
    try:
        built = RewardGrantHandler().build(
            db, GrantPayload(account_id=wid, points=10, reason="t"), "ADMIN-test")
        assert wid in built.extra_lock_ids
    finally:
        db.rollback()
        db.close()
