import uuid
import pytest

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from sqlalchemy import select

from app.database import SessionLocal

from app.models.ledger import (
    JournalTransaction,
    LedgerEntry,
)

from app.services.ledger_service import post_transaction
from app.services.reversal_service import (
    reverse_transaction,
    ReversalError,
)

from app.services.balance_service import (
    get_account_balance,
    InsufficientBalanceError,
)


@pytest.fixture
def original_transaction(funded_wallets):

    sender_id, receiver_id = funded_wallets
    db = SessionLocal()

    try:
        key = f"REVERSAL-ORIGINAL-{uuid.uuid4()}"

        result = post_transaction(
            db=db,
            transaction_type="P2P_TRANSFER",
            idempotency_key=key,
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
            created_by="REVERSAL_TEST",
        )

        return result["journal_id"], sender_id, receiver_id

    finally:
        db.close()


def test_successful_transaction_reversal(original_transaction):

    original_id, sender_id, receiver_id = original_transaction

    db = SessionLocal()

    try:
        result = reverse_transaction(
            db=db,
            original_journal_id=original_id,
            idempotency_key=f"REVERSAL-{uuid.uuid4()}",
            created_by="REVERSAL_TEST",
            reason="Incorrect transfer",
        )

        assert result["status"] == "POSTED"

        reversal = db.execute(
            select(JournalTransaction).where(
                JournalTransaction.journal_id == result["journal_id"]
            )
        ).scalar_one()

        assert reversal.transaction_type == "REVERSAL"
        assert str(reversal.reference_id) == str(original_id)

        original_entries = db.execute(
            select(LedgerEntry).where(
                LedgerEntry.journal_id == original_id
            )
        ).scalars().all()

        reversal_entries = db.execute(
            select(LedgerEntry).where(
                LedgerEntry.journal_id == reversal.journal_id
            )
        ).scalars().all()

        assert len(original_entries) == len(reversal_entries)

        original_types = {
            entry.account_id: entry.entry_type
            for entry in original_entries
        }

        for entry in reversal_entries:
            expected = (
                "CREDIT"
                if original_types[entry.account_id] == "DEBIT"
                else "DEBIT"
            )
            assert entry.entry_type == expected

        assert get_account_balance(db, sender_id) == 1000
        assert get_account_balance(db, receiver_id) == 0

    finally:
        db.close()


def test_duplicate_reversal_rejected(original_transaction):

    original_id, _, _ = original_transaction

    db = SessionLocal()

    try:
        reverse_transaction(
            db=db,
            original_journal_id=original_id,
            idempotency_key=f"REVERSAL-{uuid.uuid4()}",
            created_by="REVERSAL_TEST",
        )

        with pytest.raises(ReversalError):
            reverse_transaction(
                db=db,
                original_journal_id=original_id,
                idempotency_key=f"REVERSAL-{uuid.uuid4()}",
                created_by="REVERSAL_TEST",
            )

    finally:
        db.close()


def test_nonexistent_transaction_rejected():

    db = SessionLocal()

    try:
        with pytest.raises(ReversalError):
            reverse_transaction(
                db=db,
                original_journal_id=uuid.uuid4(),
                idempotency_key=f"REVERSAL-{uuid.uuid4()}",
                created_by="REVERSAL_TEST",
            )

    finally:
        db.close()

def test_reversal_same_idempotency_key_returns_existing_result(
    original_transaction,
):
    original_id, _, _ = original_transaction

    db = SessionLocal()
    key = f"REVERSAL-RETRY-{uuid.uuid4()}"

    try:
        first_result = reverse_transaction(
            db=db,
            original_journal_id=original_id,
            idempotency_key=key,
            created_by="REVERSAL_TEST",
            reason="Incorrect transfer",
        )

        second_result = reverse_transaction(
            db=db,
            original_journal_id=original_id,
            idempotency_key=key,
            created_by="REVERSAL_TEST",
            reason="Incorrect transfer",
        )

        assert first_result["status"] == "POSTED"
        assert second_result["status"] == "ALREADY_PROCESSED"

        assert (
            first_result["journal_id"]
            == second_result["journal_id"]
        )

    finally:
        db.close()

def test_reversal_rejected_when_receiver_has_spent_funds(
    original_transaction,
):
    original_id, sender_id, receiver_id = original_transaction

    db = SessionLocal()

    try:
        # Receiver transfers the received ₹200 back to sender.
        # This leaves the receiver with ₹0.
        post_transaction(
            db=db,
            transaction_type="P2P_TRANSFER",
            idempotency_key=f"SPEND-RECEIVED-{uuid.uuid4()}",
            entries=[
                {
                    "account_id": receiver_id,
                    "entry_type": "CREDIT",
                    "amount": "200.0000",
                    "currency": "INR",
                    "metadata": {},
                },
                {
                    "account_id": sender_id,
                    "entry_type": "DEBIT",
                    "amount": "200.0000",
                    "currency": "INR",
                    "metadata": {},
                },
            ],
            created_by="REVERSAL_TEST",
        )

        # Verify balances before reversal.
        assert get_account_balance(db, sender_id) == 1000
        assert get_account_balance(db, receiver_id) == 0

        # Reversal must fail because receiver has insufficient funds.
        with pytest.raises(InsufficientBalanceError):
            reverse_transaction(
                db=db,
                original_journal_id=original_id,
                idempotency_key=f"REVERSAL-INSUFFICIENT-{uuid.uuid4()}",
                created_by="REVERSAL_TEST",
                reason="Testing insufficient receiver balance",
            )

        # Failed reversal must not change account balances.
        assert get_account_balance(db, sender_id) == 1000
        assert get_account_balance(db, receiver_id) == 0

    finally:
        db.close()

def test_concurrent_reversal_requests_allow_only_one(
    original_transaction,
):
    original_id, sender_id, receiver_id = original_transaction

    barrier = Barrier(2)

    def attempt_reversal(request_number):
        db = SessionLocal()

        try:
            barrier.wait(timeout=10)

            return reverse_transaction(
                db=db,
                original_journal_id=original_id,
                idempotency_key=(
                    f"CONCURRENT-REVERSAL-{request_number}-{uuid.uuid4()}"
                ),
                created_by="CONCURRENCY_TEST",
                reason="Concurrent reversal test",
            )

        except ReversalError:
            return {"status": "REJECTED"}

        finally:
            db.close()

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [
            executor.submit(attempt_reversal, 1),
            executor.submit(attempt_reversal, 2),
        ]

        results = [future.result(timeout=30) for future in futures]

    statuses = [result["status"] for result in results]

    # Exactly one request must succeed.
    assert statuses.count("POSTED") == 1

    # The other request must be rejected.
    assert statuses.count("REJECTED") == 1

    # Verify that only one posted reversal exists.
    db = SessionLocal()

    try:
        reversal_count = db.execute(
            select(JournalTransaction).where(
                JournalTransaction.transaction_type == "REVERSAL",
                JournalTransaction.reference_id == original_id,
                JournalTransaction.status == "POSTED",
            )
        ).scalars().all()

        assert len(reversal_count) == 1

        assert get_account_balance(db, sender_id) == 1000
        assert get_account_balance(db, receiver_id) == 0

    finally:
        db.close()