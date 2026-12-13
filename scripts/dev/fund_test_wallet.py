from decimal import Decimal

from src.database import SessionLocal
from src.services.ledger_service import post_transaction


db = SessionLocal()

try:
    result = post_transaction(
        db=db,
        transaction_type="CUSTOMER_DEPOSIT",
        idempotency_key="TEST-OPENING-FUND-CUST001-001",
        entries=[
            {
                "account_id": 20,
                "entry_type": "DEBIT",
                "amount": Decimal("1000.0000"),
                "currency": "INR",
                "narrative": "Test wallet opening deposit",
                "metadata": {},
            },
            {
                "account_id": 7,
                "entry_type": "CREDIT",
                "amount": Decimal("1000.0000"),
                "currency": "INR",
                "narrative": "Customer deposit liability",
                "metadata": {},
            },
        ],
        created_by="TEST_SETUP",
        description="Opening funding for integration tests",
    )

    print("Funding result:", result)

except Exception as error:
    db.rollback()
    print("Funding failed:", repr(error))

finally:
    db.close()