import uuid
import pytest
from decimal import Decimal

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from app.services.balance_service import (
    get_account_balance,
    InsufficientBalanceError,
)

from sqlalchemy import select, func, text

from app.database import SessionLocal

from app.models.ledger import (
    JournalTransaction,
    LedgerEntry,
    LedgerChainState,
)

from app.services.ledger_service import (
    post_transaction,
    LedgerValidationError,
    IdempotencyConflictError,
)


# ============================================================
# TEST WALLET FIXTURE
# ============================================================

@pytest.fixture
def funded_wallets():
    """
    Create independent sender and receiver wallets for each test.
    Fund the sender through a proper double-entry deposit.
    """

    db = SessionLocal()
    suffix = uuid.uuid4().hex[:12]

    try:
        # Find Customer Wallet catalog ID.
        catalog_id = db.execute(
            text("""
                SELECT id
                FROM account_catalog
                WHERE account_code = '1001'
            """)
        ).scalar_one()

        # Create sender wallet directly through SQL.
        sender_id = db.execute(
            text("""
                INSERT INTO financial_accounts
                    (account_number, catalog_id, owner_reference,
                     currency, status)
                VALUES
                    (:account_number, :catalog_id, :owner_reference,
                     'INR', 'ACTIVE')
                RETURNING id
            """),
            {
                "account_number": f"TEST-S-{suffix}",
                "catalog_id": catalog_id,
                "owner_reference": f"TEST_SENDER_{suffix}",
            },
        ).scalar_one()

        # Create receiver wallet directly through SQL.
        receiver_id = db.execute(
            text("""
                INSERT INTO financial_accounts
                    (account_number, catalog_id, owner_reference,
                     currency, status)
                VALUES
                    (:account_number, :catalog_id, :owner_reference,
                     'INR', 'ACTIVE')
                RETURNING id
            """),
            {
                "account_number": f"TEST-R-{suffix}",
                "catalog_id": catalog_id,
                "owner_reference": f"TEST_RECEIVER_{suffix}",
            },
        ).scalar_one()

        db.commit()

        # Fund sender with ₹1,000.
        post_transaction(
            db=db,
            transaction_type="CUSTOMER_DEPOSIT",
            idempotency_key=f"TEST-FUND-{suffix}",
            entries=[
                {
                    "account_id": sender_id,
                    "entry_type": "DEBIT",
                    "amount": "1000.0000",
                    "currency": "INR",
                    "narrative": "Test wallet opening deposit",
                    "metadata": {},
                },
                {
                    "account_id": db.execute(text("SELECT id FROM financial_accounts WHERE account_number = 'SYS-2001'")).scalar_one(),
                    "entry_type": "CREDIT",
                    "amount": "1000.0000",
                    "currency": "INR",
                    "narrative": "Customer deposit liability",
                    "metadata": {},
                },
            ],
            created_by="TEST_SETUP",
            description="Opening funding for integration test",
        )

        yield sender_id, receiver_id

    except Exception:
        db.rollback()
        raise

    finally:
        db.close()


# ============================================================
# ENTRY CREATION
# ============================================================

def create_entries(sender_id, receiver_id):
    """Create a balanced INR wallet transfer."""

    return [
        {
            "account_id": sender_id,
            "entry_type": "CREDIT",
            "amount": "100.0000",
            "currency": "INR",
            "narrative": "Test wallet transfer",
            "metadata": {},
        },
        {
            "account_id": receiver_id,
            "entry_type": "DEBIT",
            "amount": "100.0000",
            "currency": "INR",
            "narrative": "Test wallet transfer",
            "metadata": {},
        },
    ]


# ============================================================
# TEST 1: SUCCESSFUL TRANSACTION
# ============================================================

def test_successful_transaction_posting(funded_wallets):

    sender_id, receiver_id = funded_wallets

    db = SessionLocal()

    try:
        key = f"TEST-{uuid.uuid4()}"

        previous_chain_hash = db.execute(
            select(LedgerChainState).where(
                LedgerChainState.id == 1
            )
        ).scalar_one().last_hash

        result = post_transaction(
            db=db,
            transaction_type="P2P_TRANSFER",
            idempotency_key=key,
            entries=create_entries(sender_id, receiver_id),
            created_by="TEST_USER",
            description="Integration test transfer",
        )

        assert result["status"] == "POSTED"
        assert result["entries_count"] == 2
        assert result["last_hash"] is not None

        journal = db.execute(
            select(JournalTransaction).where(
                JournalTransaction.idempotency_key == key
            )
        ).scalar_one()

        assert journal.status == "POSTED"

        entries = db.execute(
            select(LedgerEntry)
            .where(
                LedgerEntry.journal_id == journal.journal_id
            )
            .order_by(LedgerEntry.chain_position)
        ).scalars().all()

        assert len(entries) == 2

        assert entries[0].entry_type == "CREDIT"
        assert entries[1].entry_type == "DEBIT"

        assert entries[0].amount == entries[1].amount

        # Verify hash-chain continuity.
        assert entries[0].previous_hash == previous_chain_hash
        assert entries[1].previous_hash == entries[0].entry_hash
        assert result["last_hash"] == entries[1].entry_hash

    finally:
        db.close()


# ============================================================
# TEST 2: UNBALANCED TRANSACTION
# ============================================================

def test_unbalanced_transaction_rejected(funded_wallets):

    sender_id, receiver_id = funded_wallets

    db = SessionLocal()

    try:
        key = f"TEST-{uuid.uuid4()}"

        entries = create_entries(sender_id, receiver_id)
        entries[1]["amount"] = "50.0000"

        with pytest.raises(LedgerValidationError):

            post_transaction(
                db=db,
                transaction_type="P2P_TRANSFER",
                idempotency_key=key,
                entries=entries,
                created_by="TEST_USER",
            )

        journal_count = db.execute(
            select(func.count())
            .select_from(JournalTransaction)
            .where(
                JournalTransaction.idempotency_key == key
            )
        ).scalar_one()

        assert journal_count == 0

    finally:
        db.close()


# ============================================================
# TEST 3: INVALID ACCOUNT
# ============================================================

def test_invalid_account_rejected(funded_wallets):

    sender_id, receiver_id = funded_wallets

    db = SessionLocal()

    try:
        key = f"TEST-{uuid.uuid4()}"

        entries = create_entries(sender_id, receiver_id)
        entries[1]["account_id"] = 999999

        with pytest.raises(Exception):

            post_transaction(
                db=db,
                transaction_type="P2P_TRANSFER",
                idempotency_key=key,
                entries=entries,
                created_by="TEST_USER",
            )

        journal_count = db.execute(
            select(func.count())
            .select_from(JournalTransaction)
            .where(
                JournalTransaction.idempotency_key == key
            )
        ).scalar_one()

        assert journal_count == 0

    finally:
        db.close()


# ============================================================
# TEST 4: DUPLICATE IDEMPOTENCY KEY
# ============================================================

def test_duplicate_idempotency_key(funded_wallets):

    sender_id, receiver_id = funded_wallets

    db = SessionLocal()

    try:
        key = f"TEST-{uuid.uuid4()}"

        first_result = post_transaction(
            db=db,
            transaction_type="P2P_TRANSFER",
            idempotency_key=key,
            entries=create_entries(sender_id, receiver_id),
            created_by="TEST_USER",
        )

        entry_count_before = db.execute(
            select(func.count()).select_from(LedgerEntry)
        ).scalar_one()

        second_result = post_transaction(
            db=db,
            transaction_type="P2P_TRANSFER",
            idempotency_key=key,
            entries=create_entries(sender_id, receiver_id),
            created_by="TEST_USER",
        )

        entry_count_after = db.execute(
            select(func.count()).select_from(LedgerEntry)
        ).scalar_one()

        assert first_result["status"] == "POSTED"
        assert second_result["status"] == "ALREADY_PROCESSED"

        assert first_result["journal_id"] == second_result["journal_id"]

        assert entry_count_before == entry_count_after

    finally:
        db.close()


# ============================================================
# TEST 5: FAILED HASH GENERATION / INVALID METADATA
# ============================================================

def test_failed_hash_generation_rolls_back_journal(funded_wallets):

    sender_id, receiver_id = funded_wallets

    db = SessionLocal()

    try:
        key = f"TEST-{uuid.uuid4()}"

        entries = create_entries(sender_id, receiver_id)

        # object() cannot be JSON serialized.
        entries[0]["metadata"] = {
            "invalid": object()
        }

        with pytest.raises(TypeError):

            post_transaction(
                db=db,
                transaction_type="P2P_TRANSFER",
                idempotency_key=key,
                entries=entries,
                created_by="TEST_USER",
            )

        journal_count = db.execute(
            select(func.count())
            .select_from(JournalTransaction)
            .where(
                JournalTransaction.idempotency_key == key
            )
        ).scalar_one()

        assert journal_count == 0

        chain_state = db.execute(
            select(LedgerChainState).where(
                LedgerChainState.id == 1
            )
        ).scalar_one()

        max_position = db.execute(
            select(func.max(LedgerEntry.chain_position))
        ).scalar_one() or 0

        assert chain_state.last_position == max_position

    finally:
        db.close()


# ============================================================
# TEST 6: SAME KEY WITH DIFFERENT AMOUNT
# ============================================================

def test_same_key_with_different_amount_rejected(funded_wallets):

    sender_id, receiver_id = funded_wallets

    db = SessionLocal()

    try:
        key = f"TEST-{uuid.uuid4()}"

        post_transaction(
            db=db,
            transaction_type="P2P_TRANSFER",
            idempotency_key=key,
            entries=create_entries(sender_id, receiver_id),
            created_by="TEST_USER",
        )

        changed_entries = create_entries(sender_id, receiver_id)

        changed_entries[0]["amount"] = "500.0000"
        changed_entries[1]["amount"] = "500.0000"

        with pytest.raises(IdempotencyConflictError):

            post_transaction(
                db=db,
                transaction_type="P2P_TRANSFER",
                idempotency_key=key,
                entries=changed_entries,
                created_by="TEST_USER",
            )

    finally:
        db.close()


# ============================================================
# TEST 7: SAME KEY WITH DIFFERENT TRANSACTION TYPE
# ============================================================

def test_same_key_with_different_transaction_type_rejected(
    funded_wallets
):

    sender_id, receiver_id = funded_wallets

    db = SessionLocal()

    try:
        key = f"TEST-{uuid.uuid4()}"

        post_transaction(
            db=db,
            transaction_type="P2P_TRANSFER",
            idempotency_key=key,
            entries=create_entries(sender_id, receiver_id),
            created_by="TEST_USER",
        )

        with pytest.raises(IdempotencyConflictError):

            post_transaction(
                db=db,
                transaction_type="MERCHANT_PAYMENT",
                idempotency_key=key,
                entries=create_entries(sender_id, receiver_id),
                created_by="TEST_USER",
            )

    finally:
        db.close()

# ============================================================
# TEST 8: CONCURRENT TRANSACTIONS / DOUBLE-SPEND PREVENTION
# ============================================================

def test_concurrent_transactions_prevent_double_spending(funded_wallets):

    sender_id, receiver_id = funded_wallets

    barrier = Barrier(2)

    def execute_transfer(transaction_number):
        db = SessionLocal()

        try:
            # Make both transactions start together.
            barrier.wait(timeout=15)

            return post_transaction(
                db=db,
                transaction_type="P2P_TRANSFER",
                idempotency_key=f"CONCURRENT-{uuid.uuid4()}",
                entries=[
                    {
                        "account_id": sender_id,
                        "entry_type": "CREDIT",
                        "amount": "800.0000",
                        "currency": "INR",
                        "narrative": "Concurrent transfer",
                        "metadata": {},
                    },
                    {
                        "account_id": receiver_id,
                        "entry_type": "DEBIT",
                        "amount": "800.0000",
                        "currency": "INR",
                        "narrative": "Concurrent transfer",
                        "metadata": {},
                    },
                ],
                created_by=f"CONCURRENT_TEST_{transaction_number}",
            )

        except InsufficientBalanceError:
            return "INSUFFICIENT_BALANCE"

        finally:
            db.close()

    # Execute both transactions simultaneously.
    with ThreadPoolExecutor(max_workers=2) as executor:

        futures = [
            executor.submit(execute_transfer, 1),
            executor.submit(execute_transfer, 2),
        ]

        results = [
            future.result(timeout=30)
            for future in futures
        ]

    successful_transactions = [
        result for result in results
        if isinstance(result, dict)
        and result["status"] == "POSTED"
    ]

    rejected_transactions = [
        result for result in results
        if result == "INSUFFICIENT_BALANCE"
    ]

    # Exactly one transaction must succeed.
    assert len(successful_transactions) == 1

    # Exactly one transaction must be rejected.
    assert len(rejected_transactions) == 1

    # Verify the actual remaining wallet balance.
    db = SessionLocal()

    try:
        final_balance = get_account_balance(db, sender_id)

        assert final_balance == Decimal("200.0000")

    finally:
        db.close()