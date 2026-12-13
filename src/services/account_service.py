from sqlalchemy import select
from sqlalchemy.orm import Session

from src.models.ledger import FinancialAccount


class AccountValidationError(Exception):
    """Raised when a financial account is invalid."""
    pass


def get_active_account(
    db: Session,
    account_id: int,
    currency: str,
) -> FinancialAccount:
    """
    Retrieve and validate an active financial account.
    """

    statement = select(FinancialAccount).where(
        FinancialAccount.id == account_id
    )

    account = db.execute(statement).scalar_one_or_none()

    if account is None:
        raise AccountValidationError(
            f"Financial account {account_id} does not exist."
        )

    if account.status != "ACTIVE":
        raise AccountValidationError(
            f"Financial account {account_id} is not active."
        )

    if account.currency.strip().upper() != currency.strip().upper():
        raise AccountValidationError(
            f"Currency mismatch. Account currency: "
            f"{account.currency}, requested currency: {currency}"
        )

    return account

def lock_accounts(
    db: Session,
    account_ids: list[int],
) -> dict[int, FinancialAccount]:
    """
    Lock financial account rows in ascending ID order.

    Consistent ordering reduces deadlock risk.
    """

    unique_ids = sorted(set(account_ids))

    statement = (
        select(FinancialAccount)
        .where(FinancialAccount.id.in_(unique_ids))
        .order_by(FinancialAccount.id)
        .with_for_update()
    )

    accounts = db.execute(statement).scalars().all()

    account_map = {
        account.id: account
        for account in accounts
    }

    if len(account_map) != len(unique_ids):
        raise AccountValidationError(
            "One or more financial accounts do not exist."
        )

    return account_map
