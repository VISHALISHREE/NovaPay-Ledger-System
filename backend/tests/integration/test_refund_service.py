import uuid
import pytest

from decimal import Decimal
from sqlalchemy import select

from app.database import SessionLocal

from app.models.ledger import JournalTransaction

from app.services.ledger_service import post_transaction

from app.services.refund_service import (
    refund_transaction,
    RefundError,
)

from app.services.balance_service import get_account_balance


@pytest.fixture
def original_p2p_transaction(funded_wallets):

    sender_id, receiver_id = funded_wallets
    db = SessionLocal()

    try:
        result = post_transaction(
            db=db,
            transaction_type="P2P_TRANSFER",
            idempotency_key=f"REFUND-ORIGINAL-{uuid.uuid4()}",
            entries=[
                {
                    "account_id": sender_id,
                    "entry_type": "CREDIT",
                    "amount": "200.0000",
                    "currency": "INR",
                    "metadata": {},
                },
                {
                    "account_id": receiver_id,
                    "entry_type": "DEBIT",
                    "amount": "200.0000",
                    "currency": "INR",
                    "metadata": {},
                },
            ],
            created_by="REFUND_TEST",
        )

        return result["journal_id"], sender_id, receiver_id

    finally:
        db.close()


def test_partial_refunds(original_p2p_transaction):

    original_id, sender_id, receiver_id = original_p2p_transaction
    db = SessionLocal()

    try:
        first = refund_transaction(
            db=db,
            original_journal_id=original_id,
            amount="50.00",
            idempotency_key=f"REFUND-1-{uuid.uuid4()}",
            created_by="REFUND_TEST",
        )

        second = refund_transaction(
            db=db,
            original_journal_id=original_id,
            amount="100.00",
            idempotency_key=f"REFUND-2-{uuid.uuid4()}",
            created_by="REFUND_TEST",
        )

        assert first["status"] == "POSTED"
        assert second["status"] == "POSTED"

        assert get_account_balance(db, sender_id) == Decimal("950")
        assert get_account_balance(db, receiver_id) == Decimal("50")

    finally:
        db.close()


def test_full_refund(original_p2p_transaction):

    original_id, sender_id, receiver_id = original_p2p_transaction
    db = SessionLocal()

    try:
        result = refund_transaction(
            db=db,
            original_journal_id=original_id,
            amount="200.00",
            idempotency_key=f"FULL-REFUND-{uuid.uuid4()}",
            created_by="REFUND_TEST",
        )

        assert result["status"] == "POSTED"

        assert get_account_balance(db, sender_id) == Decimal("1000")
        assert get_account_balance(db, receiver_id) == Decimal("0")

    finally:
        db.close()


def test_over_refund_rejected(original_p2p_transaction):

    original_id, sender_id, receiver_id = original_p2p_transaction
    db = SessionLocal()

    try:
        refund_transaction(
            db=db,
            original_journal_id=original_id,
            amount="150.00",
            idempotency_key=f"REFUND-FIRST-{uuid.uuid4()}",
            created_by="REFUND_TEST",
        )

        with pytest.raises(RefundError):
            refund_transaction(
                db=db,
                original_journal_id=original_id,
                amount="100.00",
                idempotency_key=f"REFUND-OVER-{uuid.uuid4()}",
                created_by="REFUND_TEST",
            )

        assert get_account_balance(db, sender_id) == Decimal("950")
        assert get_account_balance(db, receiver_id) == Decimal("50")

    finally:
        db.close()


def test_refund_idempotency(original_p2p_transaction):

    original_id, sender_id, receiver_id = original_p2p_transaction
    db = SessionLocal()

    key = f"REFUND-RETRY-{uuid.uuid4()}"

    try:
        first = refund_transaction(
            db=db,
            original_journal_id=original_id,
            amount="50.00",
            idempotency_key=key,
            created_by="REFUND_TEST",
        )

        second = refund_transaction(
            db=db,
            original_journal_id=original_id,
            amount="50.00",
            idempotency_key=key,
            created_by="REFUND_TEST",
        )

        assert first["status"] == "POSTED"
        assert second["status"] == "ALREADY_PROCESSED"

        assert first["journal_id"] == second["journal_id"]

        assert get_account_balance(db, sender_id) == Decimal("850")
        assert get_account_balance(db, receiver_id) == Decimal("150")

        refund_count = db.execute(
            select(JournalTransaction).where(
                JournalTransaction.transaction_type == "REFUND",
                JournalTransaction.reference_id == original_id,
                JournalTransaction.status == "POSTED",
            )
        ).scalars().all()

        assert len(refund_count) == 1

    finally:
        db.close()