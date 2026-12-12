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

    def __init__(self, message, available=None, requested=None, account_id=None):
        super().__init__(message)
        self.available = available
        self.requested = requested
        self.account_id = account_id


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
            f"Requested: {credit_amount}",
            available=balance,
            requested=credit_amount,
        )

    return True

DEBIT_NORMAL_TYPES = {"ASSET", "EXPENSE", "CONTRA_REVENUE"}


def get_normal_balance(db: Session, account_id: int) -> dict:
    """Balance of ANY account (customer or system) on its normal side.

    ASSET / EXPENSE accounts: debits - credits.
    LIABILITY / EQUITY / REVENUE accounts: credits - debits.
    Only POSTED journals are counted.
    """

    from app.models.ledger import AccountCatalog

    row = db.execute(
        select(FinancialAccount, AccountCatalog)
        .join(AccountCatalog, AccountCatalog.id == FinancialAccount.catalog_id)
        .where(FinancialAccount.id == account_id)
    ).first()

    if row is None:
        return None

    account, catalog = row

    debits, credits = db.execute(
        select(
            func.coalesce(func.sum(case(
                (LedgerEntry.entry_type == "DEBIT", LedgerEntry.amount),
                else_=0)), 0),
            func.coalesce(func.sum(case(
                (LedgerEntry.entry_type == "CREDIT", LedgerEntry.amount),
                else_=0)), 0),
        )
        .join(JournalTransaction,
              LedgerEntry.journal_id == JournalTransaction.journal_id)
        .where(
            LedgerEntry.account_id == account_id,
            JournalTransaction.status == "POSTED",
        )
    ).one()

    debits, credits = Decimal(str(debits)), Decimal(str(credits))
    debit_normal = catalog.account_type in DEBIT_NORMAL_TYPES

    return {
        "account": account,
        "account_type": catalog.account_type,
        "total_debits": debits,
        "total_credits": credits,
        "balance": (debits - credits) if debit_normal else (credits - debits),
        "normal_side": "DEBIT" if debit_normal else "CREDIT",
    }



def apply_snapshot_deltas(db: Session, deltas: dict) -> None:
    """Upsert balance_snapshots inside the caller's posting transaction.

    deltas: {account_id: {"currency", "debit", "credit", "count", "position"}}
    The caller already holds row locks on every account involved.
    """

    from sqlalchemy.dialects.postgresql import insert as pg_insert
    from app.models.ledger import BalanceSnapshot

    for account_id in sorted(deltas):
        d = deltas[account_id]
        stmt = pg_insert(BalanceSnapshot).values(
            account_id=account_id,
            currency=d["currency"],
            total_debits=d["debit"],
            total_credits=d["credit"],
            entry_count=d["count"],
            last_chain_position=d["position"],
        )
        db.execute(
            stmt.on_conflict_do_update(
                index_elements=["account_id"],
                set_={
                    "total_debits": BalanceSnapshot.total_debits
                    + stmt.excluded.total_debits,
                    "total_credits": BalanceSnapshot.total_credits
                    + stmt.excluded.total_credits,
                    "entry_count": BalanceSnapshot.entry_count
                    + stmt.excluded.entry_count,
                    "last_chain_position": func.greatest(
                        BalanceSnapshot.last_chain_position,
                        stmt.excluded.last_chain_position,
                    ),
                    "updated_at": func.now(),
                },
            )
        )
