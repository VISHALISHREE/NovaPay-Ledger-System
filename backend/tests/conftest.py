import uuid
import pytest

from sqlalchemy import text

from app.database import SessionLocal
from app.services.ledger_service import post_transaction


@pytest.fixture
def funded_wallets():
    """
    Create independent sender and receiver wallets.
    Fund sender with INR 1,000 using a proper deposit transaction.
    """

    db = SessionLocal()
    suffix = uuid.uuid4().hex[:12]

    try:
        catalog_id = db.execute(
            text("""
                SELECT id
                FROM account_catalog
                WHERE account_code = '1001'
            """)
        ).scalar_one()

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

        # Look the liability account up by number; never hardcode its ID.
        deposit_liability_id = db.execute(
            text("""
                SELECT id FROM financial_accounts
                WHERE account_number = 'SYS-2001'
            """)
        ).scalar_one()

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
                    "metadata": {},
                },
                {
                    "account_id": deposit_liability_id,
                    "entry_type": "CREDIT",
                    "amount": "1000.0000",
                    "currency": "INR",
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