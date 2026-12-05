from sqlalchemy import text

from app.database import SessionLocal
from app.services.account_service import (
    get_active_account,
    AccountValidationError,
)


def _cust001_id(db):
    return db.execute(text(
        "SELECT id FROM financial_accounts "
        "WHERE account_number = 'WALLET-CUST001-INR'")).scalar_one()


def test_customer_wallet_exists():

    db = SessionLocal()

    try:
        account = get_active_account(
            db=db,
            account_id=_cust001_id(db),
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
                account_id=_cust001_id(db),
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