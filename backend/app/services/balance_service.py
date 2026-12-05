from decimal import Decimal

from sqlalchemy import select, func, case
from sqlalchemy.orm import Session

from app.models.ledger import (
    FinancialAccount,
    LedgerEntry,
    JournalTransaction,
)


class InsufficientBalanceError(Exception):
    """Raised when a customer wallet has insufficient funds."""
    pass


def get_account_balance(
    db: Session,
    account_id: int,
) -> Decimal:
    """
    Calculate the balance of a customer wallet.

    Customer wallets are ASSET accounts:
    DEBIT increases the balance.
    CREDIT decreases the balance.
    """

    account = db.execute(
        select(FinancialAccount).where(
            FinancialAccount.id == account_id
        )
    ).scalar_one_or_none()

    if account is None:
        raise ValueError(f"Account {account_id} does not exist.")

    if account.owner_reference == "NOVAPAY_SYSTEM":
        raise ValueError(
            "Balance validation is only supported for customer wallets."
        )

    statement = (
        select(
            func.coalesce(
                func.sum(
                    case(
                        (
                            LedgerEntry.entry_type == "DEBIT",
                            LedgerEntry.amount,
                        ),
                        else_=-LedgerEntry.amount,
                    )
                ),
                0,
            )
        )
        .join(
            JournalTransaction,
            LedgerEntry.journal_id == JournalTransaction.journal_id,
        )
        .where(
            LedgerEntry.account_id == account_id,
            JournalTransaction.status == "POSTED",
        )
    )

    balance = db.execute(statement).scalar_one()

    return Decimal(str(balance))


def validate_sufficient_balance(
    balance: Decimal,
    credit_amount: Decimal,
):
    """Validate whether a wallet can afford a credit entry."""

    if credit_amount <= 0:
        raise ValueError("Credit amount must be positive.")

    if balance < credit_amount:
        raise InsufficientBalanceError(
            f"Insufficient funds. Available: {balance}, "
            f"Requested: {credit_amount}"
        )

    return True