"""Helpers shared by transaction handlers."""

from datetime import datetime, time, timezone
from decimal import Decimal, ROUND_HALF_EVEN

from sqlalchemy import func, select

from app import config
from app.errors import business_rule, forbidden, not_found
from app.models.ledger import (
    AccountCatalog,
    FinancialAccount,
    JournalTransaction,
    LedgerEntry,
)

CUSTOMER_WALLET_CODES = ("1001", "1002", "1003")
SYSTEM_OWNER = "NOVAPAY_SYSTEM"
CENT = Decimal("0.0001")


def quantize(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_EVEN)


def is_privileged(actor: str) -> bool:
    return actor.startswith(config.PRIVILEGED_ACTOR_PREFIXES)


def load_wallet(db, account_id: int, label: str = "Account") -> FinancialAccount:
    """Load a customer wallet; 404 if missing, 422 if not a customer wallet."""

    row = db.execute(
        select(FinancialAccount, AccountCatalog.account_code)
        .join(AccountCatalog, AccountCatalog.id == FinancialAccount.catalog_id)
        .where(FinancialAccount.id == account_id)
    ).first()

    if row is None:
        raise not_found(
            "ACCOUNT_NOT_FOUND",
            f"{label} {account_id} does not exist.",
            {"account_id": account_id},
        )

    account, code = row

    if account.owner_reference == SYSTEM_OWNER or code not in CUSTOMER_WALLET_CODES:
        raise business_rule(
            "ACCOUNT_INVALID",
            "TXN_4002",
            f"{label} {account_id} is not a customer wallet.",
            {"account_id": account_id},
        )

    return account


def require_active(account: FinancialAccount, label: str = "Account") -> None:
    if account.status != "ACTIVE":
        raise business_rule(
            "ACCOUNT_INVALID",
            "TXN_4002",
            f"{label} {account.id} is not active.",
            {"account_id": account.id, "status": account.status},
        )


def require_currency(account: FinancialAccount, currency: str) -> None:
    if account.currency.strip().upper() != currency:
        raise business_rule(
            "ACCOUNT_INVALID",
            "TXN_4002",
            f"Currency mismatch for account {account.id}: account is "
            f"{account.currency.strip()}, request is {currency}.",
            {"account_id": account.id},
        )


def require_owner(actor: str, account: FinancialAccount) -> None:
    """The acting user must own the wallet being debited (or be privileged)."""

    if is_privileged(actor):
        return
    if account.owner_reference != actor:
        raise forbidden(
            f"User is not authorised to move funds from account {account.id}."
        )


def system_account_id(db, code: str, currency: str) -> int:
    """Resolve a NovaPay system account by catalog code and currency."""

    account_id = db.execute(
        select(FinancialAccount.id)
        .join(AccountCatalog, AccountCatalog.id == FinancialAccount.catalog_id)
        .where(
            AccountCatalog.account_code == code,
            FinancialAccount.owner_reference == SYSTEM_OWNER,
            FinancialAccount.currency == currency,
            FinancialAccount.status == "ACTIVE",
        )
        .order_by(FinancialAccount.id)
        .limit(1)
    ).scalar_one_or_none()

    if account_id is None:
        raise business_rule(
            "UNSUPPORTED_CURRENCY",
            "TXN_4005",
            f"No system account {code} is configured for currency {currency}.",
            {"account_code": code, "currency": currency},
        )

    return account_id


def check_limit(amount: Decimal, limit: Decimal, what: str, currency: str) -> None:
    if amount > limit:
        raise business_rule(
            "LIMIT_EXCEEDED",
            "TXN_4003",
            f"{what} of {currency} {amount} exceeds the limit of {limit}.",
            {"limit": str(limit), "requested_amount": str(amount)},
        )


def daily_total(db, account_id, transaction_types, entry_type) -> Decimal:
    """Gross POSTED volume on one wallet since 00:00 UTC today.

    Gross by design: reversals are not netted off, so a reversal never
    re-opens limit headroom.
    """

    start = datetime.combine(
        datetime.now(timezone.utc).date(), time.min, tzinfo=timezone.utc
    )

    total = db.execute(
        select(func.coalesce(func.sum(LedgerEntry.amount), 0))
        .join(JournalTransaction,
              LedgerEntry.journal_id == JournalTransaction.journal_id)
        .where(
            LedgerEntry.account_id == account_id,
            LedgerEntry.entry_type == entry_type,
            JournalTransaction.transaction_type.in_(transaction_types),
            JournalTransaction.status == "POSTED",
            LedgerEntry.effective_date >= start,
        )
    ).scalar_one()

    return Decimal(str(total))


def line(account_id, entry_type, amount, currency, narrative, tx_type, **meta):
    return {
        "account_id": account_id,
        "entry_type": entry_type,
        "amount": amount,
        "currency": currency,
        "reference_type": tx_type,
        "narrative": narrative,
        "metadata": meta,
    }


def fee_recognition_lines(payer_wallet_id, fee, currency, tx_type, db, label):
    """Four-line fee pattern for a fee charged to a customer wallet.

    The wallet is an ASSET that mirrors the customer's balance, so charging a
    fee must (1) move the value out of the customer's wallet into NovaPay's own
    wallet account (asset reallocation) and (2) shrink the deposit liability
    while recognising revenue. Net effect: assets unchanged, liabilities -fee,
    revenue +fee (A = L + E holds). See docs/architecture/ADR-006.
    """

    return [
        line(payer_wallet_id, "CREDIT", fee, currency,
             f"{label}: fee charged", tx_type, fee_component="FEE"),
        line(system_account_id(db, "1001", currency), "DEBIT", fee, currency,
             f"{label}: fee received by NovaPay", tx_type, fee_component="FEE"),
        line(system_account_id(db, "2001", currency), "DEBIT", fee, currency,
             f"{label}: customer liability reduced by fee", tx_type,
             fee_component="FEE"),
        line(system_account_id(db, "4001", currency), "CREDIT", fee, currency,
             f"{label}: transaction fee revenue", tx_type, fee_component="FEE"),
    ]
