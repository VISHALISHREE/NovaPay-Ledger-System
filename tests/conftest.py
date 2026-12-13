import uuid
import pytest

from sqlalchemy import text

from src.database import SessionLocal
from src.services.ledger_service import post_transaction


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

# ----------------------------------------------------------------------
# Shared factories for API-level tests
# ----------------------------------------------------------------------

from decimal import Decimal  # noqa: E402


@pytest.fixture
def wallet_factory():
    """Return make(owner=None, currency='INR', balance='0') -> (id, owner)."""

    def make(owner=None, currency="INR", balance="0", status="ACTIVE"):
        db = SessionLocal()
        suffix = uuid.uuid4().hex[:12]
        owner = owner or f"USER_{suffix}"
        try:
            catalog_code = {"INR": "1001", "USD": "1002", "EUR": "1003"}[currency]
            catalog_id = db.execute(
                text("SELECT id FROM account_catalog WHERE account_code=:c"),
                {"c": catalog_code},
            ).scalar_one()
            wallet_id = db.execute(
                text("""
                    INSERT INTO financial_accounts
                        (account_number, catalog_id, owner_reference,
                         currency, status)
                    VALUES (:n, :c, :o, :cur, :s) RETURNING id
                """),
                {"n": f"TEST-W-{suffix}", "c": catalog_id, "o": owner,
                 "cur": currency, "s": status},
            ).scalar_one()
            db.commit()

            if Decimal(balance) > 0:
                number = ("SYS-2001" if currency == "INR"
                          else f"SYS-2001-{currency}")
                liability_id = db.execute(text(
                    "SELECT id FROM financial_accounts "
                    "WHERE account_number = :n"), {"n": number}).scalar_one()
                post_transaction(
                    db=db,
                    transaction_type="CUSTOMER_DEPOSIT",
                    idempotency_key=f"TEST-FUND-{suffix}",
                    entries=[
                        {"account_id": wallet_id, "entry_type": "DEBIT",
                         "amount": balance, "currency": currency,
                         "metadata": {}},
                        {"account_id": liability_id, "entry_type": "CREDIT",
                         "amount": balance, "currency": currency,
                         "metadata": {}},
                    ],
                    created_by="TEST_SETUP",
                    description="Test funding",
                )
            return wallet_id, owner
        finally:
            db.close()

    return make


@pytest.fixture(scope="session")
def client():
    from fastapi.testclient import TestClient
    from src.main import app

    return TestClient(app, raise_server_exceptions=False)


def new_key() -> str:
    return f"key-{uuid.uuid4().hex}"
