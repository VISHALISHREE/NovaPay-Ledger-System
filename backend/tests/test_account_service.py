from app.database import SessionLocal
from app.services.account_service import (
    get_active_account,
    AccountValidationError,
)


def test_customer_wallet_exists():

    db = SessionLocal()

    try:
        account = get_active_account(
            db=db,
            account_id=20,
            currency="INR",
        )

        assert account.account_number == "WALLET-CUST001-INR"
        assert account.status == "ACTIVE"

    finally:
        db.close()


def test_incorrect_currency_rejected():

    db = SessionLocal()

    try:
        try:
            get_active_account(
                db=db,
                account_id=20,
                currency="USD",
            )
            assert False, "Expected currency validation error"

        except AccountValidationError:
            pass

    finally:
        db.close()


def test_nonexistent_account_rejected():

    db = SessionLocal()

    try:
        try:
            get_active_account(
                db=db,
                account_id=9999,
                currency="INR",
            )
            assert False, "Expected account validation error"

        except AccountValidationError:
            pass

    finally:
        db.close()