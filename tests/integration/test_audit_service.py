from types import SimpleNamespace
from unittest.mock import MagicMock
from decimal import Decimal
from datetime import datetime, timezone
from src.database import SessionLocal
from src.services.audit_service import verify_ledger_integrity

def make_entry(
    position,
    previous_hash,
    entry_hash,
    amount=Decimal("100.0000")
):
    return SimpleNamespace(
        chain_position=position,
        journal_id="test-journal",
        account_id=1,
        entry_type="DEBIT",
        amount=amount,
        currency="INR ",
        effective_date=datetime(2026, 12, 4, tzinfo=timezone.utc),
        created_by="test-user",
        reference_type=None,
        reference_id=None,
        narrative="Test entry",
        entry_metadata={},
        idempotency_key=f"test-key:{position}",
        previous_hash=previous_hash,
        entry_hash=entry_hash,
    )


def create_mock_db(entries, last_hash, last_position):
    mock_db = MagicMock()

    entries_result = MagicMock()
    entries_result.scalars.return_value.all.return_value = entries

    chain_state = SimpleNamespace(
        id=1,
        last_hash=last_hash,
        last_position=last_position,
    )

    chain_result = MagicMock()
    chain_result.scalar_one_or_none.return_value = chain_state

    mock_db.execute.side_effect = [
        entries_result,
        chain_result,
    ]

    return mock_db


def test_audit_detects_modified_entry_amount():
    original_entry = make_entry(
        position=1,
        previous_hash=None,
        entry_hash="incorrect-stored-hash",
    )

    original_entry.amount = Decimal("500.0000")

    db = create_mock_db(
        [original_entry],
        last_hash=original_entry.entry_hash,
        last_position=1,
    )

    result = verify_ledger_integrity(db)

    assert result["status"] == "FAILED"
    assert any(
        error["type"] == "HASH_MISMATCH"
        for error in result["errors"]
    )


def test_audit_detects_broken_previous_hash():
    first_entry = make_entry(
        position=1,
        previous_hash=None,
        entry_hash="first-hash",
    )

    second_entry = make_entry(
        position=2,
        previous_hash="tampered-previous-hash",
        entry_hash="second-hash",
    )

    db = create_mock_db(
        [first_entry, second_entry],
        last_hash="second-hash",
        last_position=2,
    )

    result = verify_ledger_integrity(db)

    assert result["status"] == "FAILED"
    assert any(
        error["type"] == "BROKEN_HASH_LINK"
        for error in result["errors"]
    )


def test_audit_detects_chain_position_mismatch():
    entry = make_entry(
        position=1,
        previous_hash=None,
        entry_hash="stored-hash",
    )

    db = create_mock_db(
        [entry],
        last_hash="stored-hash",
        last_position=5,
    )

    result = verify_ledger_integrity(db)

    assert result["status"] == "FAILED"
    assert any(
        error["type"] == "CHAIN_POSITION_MISMATCH"
        for error in result["errors"]
    )

def test_complete_ledger_integrity(funded_wallets):
    # funded_wallets guarantees at least one posted journal exists, so this
    # test no longer depends on data left behind by earlier runs.

    db = SessionLocal()

    try:
        result = verify_ledger_integrity(db)

        assert result["status"] == "VERIFIED"
        assert result["total_entries"] > 0
        assert result["verified_entries"] == result["total_entries"]
        assert result["failed_checks"] == 0
        assert result["errors"] == []

    finally:
        db.close()