"""Helpers shared by transaction handlers."""

from datetime import datetime, time, timezone
from decimal import Decimal, ROUND_HALF_EVEN

from sqlalchemy import func, select, text

from src import config
from src.errors import business_rule, forbidden, not_found
from src.models.ledger import (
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


def require_active(account: FinancialAccount, label: str = "Account", allow_closing: bool = False) -> None:
    """Accounts must be ACTIVE. A CLOSING account (closure in progress, Part B scenario 4) accepts only the transactions
    that closure itself needs: those handlers pass allow_closing=True; everything else is refused."""
    if account.status == "CLOSING" and allow_closing:
        return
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


# ----------------------------------------------------------------------
# Reusable balanced journal patterns (see ADR-006).
#
# Invariant kept by every pattern:  sum(customer wallets) == balance(2001),
# and assets = liabilities + equity for the journal itself.
# ----------------------------------------------------------------------

def charge_lines(db, payer_wallet_id, amount, currency, tx_type, label,
                 credit_code, component):
    """Customer pays `amount` to NovaPay (fee/tax). 4 lines:
    Cr wallet, Dr SYS-1001 (own cash), Dr 2001 (liability down), Cr <credit_code>
    (4001 fee revenue, 2020 tax payable, 4002 interest income, ...)."""

    m = {"component": component}
    return [
        line(payer_wallet_id, "CREDIT", amount, currency,
             f"{label}: {component.lower()} charged", tx_type, **m),
        line(system_account_id(db, "1001", currency), "DEBIT", amount, currency,
             f"{label}: {component.lower()} received by NovaPay", tx_type, **m),
        line(system_account_id(db, "2001", currency), "DEBIT", amount, currency,
             f"{label}: customer liability reduced", tx_type, **m),
        line(system_account_id(db, credit_code, currency), "CREDIT", amount,
             currency, f"{label}: {component.lower()}", tx_type, **m),
    ]


def credit_to_wallet_lines(db, wallet_id, amount, currency, tx_type, label,
                           debit_code, component, **meta):
    """NovaPay gives the customer `amount` (cashback, promo, interest net,
    points). 4 lines: Dr wallet, Cr SYS-1001, Dr <debit_code> (expense or
    liability being settled), Cr 2001 (liability up)."""

    m = {"component": component, **meta}
    return [
        line(wallet_id, "DEBIT", amount, currency,
             f"{label}: credited to wallet", tx_type, **m),
        line(system_account_id(db, "1001", currency), "CREDIT", amount, currency,
             f"{label}: paid from NovaPay funds", tx_type, **m),
        line(system_account_id(db, debit_code, currency), "DEBIT", amount,
             currency, f"{label}: funding source", tx_type, **m),
        line(system_account_id(db, "2001", currency), "CREDIT", amount, currency,
             f"{label}: customer liability increased", tx_type, **m),
    ]


def third_party_payment_lines(db, wallet_id, amount, currency, tx_type, label,
                              **meta):
    """Customer pays a third party (merchant/biller). 4 lines:
    Cr wallet, Dr 2001, Cr 2002 payable to third party, Dr 1010 settlement asset."""

    m = {"component": "PRINCIPAL", **meta}
    return [
        line(wallet_id, "CREDIT", amount, currency, f"{label}: payment", tx_type, **m),
        line(system_account_id(db, "2001", currency), "DEBIT", amount, currency,
             f"{label}: customer liability reduced", tx_type, **m),
        line(system_account_id(db, "2002", currency), "CREDIT", amount, currency,
             f"{label}: payable to third party", tx_type, **m),
        line(system_account_id(db, "1010", currency), "DEBIT", amount, currency,
             f"{label}: settlement pending", tx_type, **m),
    ]


def fee_recognition_lines(payer_wallet_id, fee, currency, tx_type, db, label):
    return charge_lines(db, payer_wallet_id, fee, currency, tx_type, label,
                        "4001", "FEE")


# ----------------------------------------------------------------------
# Derived-state helpers (the immutable ledger is the source of truth)
# ----------------------------------------------------------------------

def require_privileged(actor: str, what: str) -> None:
    if not is_privileged(actor):
        raise forbidden(f"{what} requires an administrative actor.")


def end_of_day(d) -> datetime:
    return datetime.combine(d, time.max, tzinfo=timezone.utc)


def today_utc():
    return datetime.now(timezone.utc).date()


def add_months(d, months: int):
    import calendar
    month_index = d.month - 1 + months
    year = d.year + month_index // 12
    month = month_index % 12 + 1
    day = min(d.day, calendar.monthrange(year, month)[1])
    return d.replace(year=year, month=month, day=day)


def balance_as_of(db, account_id: int, as_of: datetime) -> Decimal:
    """Wallet (asset) balance = debits - credits, POSTED, effective <= as_of."""

    value = db.execute(text("""
        SELECT COALESCE(SUM(CASE WHEN l.entry_type='DEBIT'
                                 THEN l.amount ELSE -l.amount END), 0)
        FROM ledger_entries l
        JOIN journal_transactions j ON j.journal_id = l.journal_id
        WHERE l.account_id = :a AND j.status = 'POSTED'
          AND l.effective_date <= :t
    """), {"a": account_id, "t": as_of}).scalar_one()
    return Decimal(value)


def advisory_lock(db, key: str) -> None:
    """Transaction-scoped lock for rules that span accounts (campaign caps,
    bill uniqueness). Always taken AFTER the account row locks."""

    db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
               {"k": key})


def ledger_sum(db, *, account_id=None, entry_type=None, tx_types=None,
               meta: dict | None = None, reference_id=None,
               exclude_reversed=False) -> Decimal:
    """SUM(amount) of POSTED entries filtered by account/type/metadata."""

    clauses, params = ["j.status = 'POSTED'"], {}
    if account_id is not None:
        clauses.append("l.account_id = :acct"); params["acct"] = account_id
    if entry_type:
        clauses.append("l.entry_type = :et"); params["et"] = entry_type
    if tx_types:
        clauses.append("j.transaction_type = ANY(:tt)"); params["tt"] = list(tx_types)
    if reference_id is not None:
        clauses.append("l.reference_id = :ref"); params["ref"] = reference_id
    for i, (k, v) in enumerate((meta or {}).items()):
        clauses.append(f"l.metadata->>'{k}' = :m{i}"); params[f"m{i}"] = str(v)
    if exclude_reversed:
        clauses.append("NOT EXISTS (SELECT 1 FROM journal_transactions r "
                       "WHERE r.transaction_type='REVERSAL' AND r.status='POSTED' "
                       "AND r.reference_id = j.journal_id)")

    value = db.execute(text(f"""
        SELECT COALESCE(SUM(l.amount), 0)
        FROM ledger_entries l
        JOIN journal_transactions j ON j.journal_id = l.journal_id
        WHERE {' AND '.join(clauses)}
    """), params).scalar_one()
    return Decimal(value)


def ledger_count(db, **kw) -> int:
    kw2 = dict(kw)
    clauses, params = ["j.status = 'POSTED'"], {}
    if kw2.get("account_id") is not None:
        clauses.append("l.account_id = :acct"); params["acct"] = kw2["account_id"]
    if kw2.get("tx_types"):
        clauses.append("j.transaction_type = ANY(:tt)"); params["tt"] = list(kw2["tx_types"])
    if kw2.get("entry_type"):
        clauses.append("l.entry_type = :et"); params["et"] = kw2["entry_type"]
    for i, (k, v) in enumerate((kw2.get("meta") or {}).items()):
        clauses.append(f"l.metadata->>'{k}' = :m{i}"); params[f"m{i}"] = str(v)
    if kw2.get("exclude_reversed"):
        clauses.append("NOT EXISTS (SELECT 1 FROM journal_transactions r "
                       "WHERE r.transaction_type='REVERSAL' AND r.status='POSTED' "
                       "AND r.reference_id = j.journal_id)")
    return db.execute(text(f"""
        SELECT COUNT(DISTINCT j.journal_id)
        FROM ledger_entries l JOIN journal_transactions j
          ON j.journal_id = l.journal_id
        WHERE {' AND '.join(clauses)}
    """), params).scalar_one()


def fetch_one(db, sql: str, **params):
    return db.execute(text(sql), params).mappings().first()


# ----------------------------------------------------------------------
# Refund / reversal accounting shared by types 16, 17, 18 and REVERSAL
# ----------------------------------------------------------------------

RETURN_TYPES = ("REFUND", "REFUND_FULL", "REFUND_PARTIAL", "CHARGEBACK")
THIRD_PARTY_TYPES = ("MERCHANT_PAYMENT_QR", "MERCHANT_PAYMENT_ONLINE",
                     "BILL_PAYMENT")


def original_payment(db, journal_id) -> dict | None:
    """Describe a refundable customer payment from its immutable entries.

    Handles third-party payments (merchant/bill) and P2P transfers, including
    legacy P2P journals that carry no component tags.
    """

    j = db.execute(text(
        "SELECT transaction_type, status, posted_at FROM journal_transactions "
        "WHERE journal_id = :id"), {"id": journal_id}).first()
    if j is None:
        return None

    rows = db.execute(text("""
        SELECT l.account_id, l.entry_type, l.amount, l.currency, l.metadata,
               a.owner_reference
        FROM ledger_entries l JOIN financial_accounts a ON a.id = l.account_id
        WHERE l.journal_id = :id ORDER BY l.chain_position
    """), {"id": journal_id}).all()

    out = {"type": j[0], "status": j[1], "posted_at": j[2], "payer": None,
           "payee": None, "currency": None, "principal": Decimal(0),
           "fee": Decimal(0), "tax": Decimal(0), "merchant_id": None}

    for account_id, side, amount, cur, meta, owner in rows:
        if owner == SYSTEM_OWNER:
            continue
        comp = meta.get("component")
        if side == "CREDIT" and comp in (None, "PRINCIPAL") and out["payer"] is None:
            out.update(payer=account_id, currency=cur.strip(), principal=amount,
                       merchant_id=meta.get("merchant_id"))
        elif side == "CREDIT" and comp == "FEE" and account_id == out["payer"]:
            out["fee"] += amount
        elif side == "CREDIT" and comp == "TAX" and account_id == out["payer"]:
            out["tax"] += amount
        elif side == "DEBIT" and comp in (None, "PRINCIPAL") and out["payee"] is None:
            out["payee"] = account_id
    return out


def returned_principal(db, original_id, payer_id) -> Decimal:
    """Principal already handed back for this original (refunds, chargebacks).

    One definition used by every return path, so they can never double-return.
    """

    value = db.execute(text("""
        SELECT COALESCE(SUM(l.amount), 0)
        FROM ledger_entries l
        JOIN journal_transactions j ON j.journal_id = l.journal_id
        WHERE l.account_id = :w AND l.entry_type = 'DEBIT'
          AND l.reference_id = :orig AND j.status = 'POSTED'
          AND j.transaction_type = ANY(:types)
          AND COALESCE(l.metadata->>'component', 'PRINCIPAL') = 'PRINCIPAL'
          AND NOT EXISTS (SELECT 1 FROM journal_transactions r
                WHERE r.transaction_type = 'REVERSAL' AND r.status = 'POSTED'
                  AND r.reference_id = j.journal_id)
    """), {"w": payer_id, "orig": original_id,
           "types": list(RETURN_TYPES)}).scalar_one()
    return Decimal(value)


def returned_component(db, original_id, payer_id, component) -> Decimal:
    value = db.execute(text("""
        SELECT COALESCE(SUM(l.amount), 0)
        FROM ledger_entries l
        JOIN journal_transactions j ON j.journal_id = l.journal_id
        WHERE l.account_id = :w AND l.entry_type = 'DEBIT'
          AND l.reference_id = :orig AND j.status = 'POSTED'
          AND j.transaction_type = ANY(:types)
          AND l.metadata->>'component' = :c
          AND NOT EXISTS (SELECT 1 FROM journal_transactions r
                WHERE r.transaction_type = 'REVERSAL' AND r.status = 'POSTED'
                  AND r.reference_id = j.journal_id)
    """), {"w": payer_id, "orig": original_id, "c": component,
           "types": list(RETURN_TYPES)}).scalar_one()
    return Decimal(value)


def is_reversed(db, journal_id) -> bool:
    return db.execute(text(
        "SELECT 1 FROM journal_transactions WHERE transaction_type='REVERSAL' "
        "AND status='POSTED' AND reference_id=:id"), {"id": journal_id}).first() is not None


def uncharge_lines(db, wallet_id, amount, currency, tx_type, label,
                   debit_code, component, original_id):
    """Return a previously charged fee/tax to the customer (4 lines):
    Dr wallet / Cr SYS-1001 / Cr 2001 / Dr <4001 or 2020>."""

    def ln(acct, side, text_):
        e = line(acct, side, amount, currency, f"{label}: {text_}", tx_type,
                 component=component, original_journal_id=str(original_id))
        e["reference_id"] = original_id
        return e

    return [
        ln(wallet_id, "DEBIT", f"{component.lower()} returned"),
        ln(system_account_id(db, "1001", currency), "CREDIT",
           f"{component.lower()} returned from NovaPay funds"),
        ln(system_account_id(db, "2001", currency), "CREDIT",
           "customer liability increased"),
        ln(system_account_id(db, debit_code, currency), "DEBIT",
           f"{component.lower()} reversed"),
    ]
