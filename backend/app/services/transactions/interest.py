"""Types 8 and 9: interest accrual (daily) and payout (monthly).

Accrual (ACT/365 day count, spec A4.2):  Dr 5003 Interest Expense / Cr 2010
Interest Payable, tagged with the customer wallet (metadata.customer_account_id)
so the accrued balance per customer is derivable from the immutable ledger.

Payout of accrued interest I with TDS T (net N = I - T):
  Dr 2010 I                          payable to the customer settled
  Cr 2001 N / Cr 2020 T              customer liability up by the net; tax owed
  Dr wallet N / Cr SYS-1001 N        value moves into the customer's wallet
Spec prints "Credit: Wallet", which would reduce an ASSET wallet (ADR-006).
"""

import re
from datetime import date
from decimal import Decimal

from pydantic import Field

from app import config
from app.errors import ApiError, business_rule
from app.services.transactions.base import (
    BasePayload, BuiltTransaction, TransactionHandler, register,
)
from app.services.transactions.common import (
    balance_as_of, end_of_day, ledger_count, ledger_sum, line, load_wallet,
    quantize, require_active, system_account_id, today_utc,
)

PAN_RE = re.compile(r"^[A-Z]{5}[0-9]{4}[A-Z]$")
DAYS_IN_YEAR = Decimal(365)


class AccrualPayload(BasePayload):
    account_id: int
    accrual_date: date


class InterestAccrualHandler(TransactionHandler):
    transaction_type = "INTEREST_ACCRUAL"
    type_number = 8
    title = "Interest Accrual (Daily)"
    payload_model = AccrualPayload

    def build(self, db, p, actor):
        if p.accrual_date > today_utc():
            raise business_rule("VALIDATION_ERROR", "TXN_4220",
                                "Accrual date cannot be in the future.")
        wallet = load_wallet(db, p.account_id)
        require_active(wallet)
        cur = wallet.currency.strip()

        balance = balance_as_of(db, wallet.id, end_of_day(p.accrual_date))
        if balance < config.MIN_INTEREST_BALANCE:
            raise business_rule(
                "BELOW_MINIMUM_BALANCE", "TXN_4015",
                f"Balance {balance} is below the interest-bearing minimum "
                f"of {config.MIN_INTEREST_BALANCE}.",
                {"balance": str(balance)})

        rate = config.SAVINGS_INTEREST_RATE
        amount = quantize(balance * rate / DAYS_IN_YEAR)
        if amount <= 0:
            raise business_rule("VALIDATION_ERROR", "TXN_4220",
                                "Computed interest rounds to zero.")

        t = self.transaction_type
        meta = {"customer_account_id": str(wallet.id),
                "accrual_date": p.accrual_date.isoformat(),
                "annual_rate": str(rate), "day_count": "ACT/365",
                "balance_basis": str(balance)}
        entries = [
            line(system_account_id(db, "5003", cur), "DEBIT", amount, cur,
                 "Daily interest expense", t, **meta),
            line(system_account_id(db, "2010", cur), "CREDIT", amount, cur,
                 "Interest payable to customer", t, **meta),
        ]
        return BuiltTransaction(
            entries, f"Interest accrual for wallet {wallet.id} on "
                     f"{p.accrual_date.isoformat()}",
            extra_lock_ids=[wallet.id])

    def check_limits(self, db, p, built):
        if ledger_count(db, tx_types=[self.transaction_type],
                        meta={"customer_account_id": p.account_id,
                              "accrual_date": p.accrual_date.isoformat()},
                        exclude_reversed=True):
            raise business_rule(
                "ALREADY_ACCRUED", "TXN_4016",
                f"Interest for {p.accrual_date} was already accrued.")


def accrued_interest(db, wallet_id: int, currency: str) -> Decimal:
    payable = system_account_id(db, "2010", currency)
    meta = {"customer_account_id": wallet_id}
    credits = ledger_sum(db, account_id=payable, entry_type="CREDIT",
                         tx_types=["INTEREST_ACCRUAL"], meta=meta,
                         exclude_reversed=True)
    debits = ledger_sum(db, account_id=payable, entry_type="DEBIT",
                        tx_types=["INTEREST_PAYOUT"], meta=meta,
                        exclude_reversed=True)
    return credits - debits


class PayoutPayload(BasePayload):
    account_id: int
    period: str = Field(pattern=r"^\d{4}-(0[1-9]|1[0-2])$")
    pan: str | None = None
    expected_amount: Decimal | None = None


class InterestPayoutHandler(TransactionHandler):
    transaction_type = "INTEREST_PAYOUT"
    type_number = 9
    title = "Interest Payout (Monthly)"
    payload_model = PayoutPayload

    def _compute(self, db, p, wallet):
        cur = wallet.currency.strip()
        accrued = accrued_interest(db, wallet.id, cur)
        if accrued <= 0:
            raise business_rule("NOTHING_TO_PAY", "TXN_4017",
                                "No accrued interest to pay out.")
        if p.expected_amount is not None and p.expected_amount != accrued:
            raise business_rule(
                "ACCRUED_AMOUNT_MISMATCH", "TXN_4018",
                "Expected payout does not equal the accrued balance.",
                {"accrued": str(accrued), "expected": str(p.expected_amount)})
        rate = config.TDS_RATE if p.pan else config.TDS_RATE_NO_PAN
        tds = quantize(accrued * rate)
        return cur, accrued, tds, accrued - tds

    def build(self, db, p, actor):
        if p.pan is not None and not PAN_RE.match(p.pan):
            raise business_rule("VALIDATION_ERROR", "TXN_4220",
                                "PAN must match the format AAAAA9999A.")
        wallet = load_wallet(db, p.account_id)
        require_active(wallet)
        cur, accrued, tds, net = self._compute(db, p, wallet)

        t = self.transaction_type
        meta = {"customer_account_id": str(wallet.id), "period": p.period,
                "gross_interest": str(accrued), "tds": str(tds)}
        entries = [
            line(system_account_id(db, "2010", cur), "DEBIT", accrued, cur,
                 "Accrued interest settled", t, **meta),
            line(system_account_id(db, "2001", cur), "CREDIT", net, cur,
                 "Customer liability increased by net interest", t, **meta),
            line(wallet.id, "DEBIT", net, cur, "Interest credited", t, **meta),
            line(system_account_id(db, "1001", cur), "CREDIT", net, cur,
                 "Interest paid from NovaPay funds", t, **meta),
        ]
        if tds > 0:
            entries.append(line(system_account_id(db, "2020", cur), "CREDIT",
                                tds, cur, "TDS withheld", t, **meta))
        return BuiltTransaction(
            entries, f"Interest payout {p.period} to wallet {wallet.id}",
            context={"gross": str(accrued), "tds": str(tds), "net": str(net)},
            extra_lock_ids=[wallet.id])

    def check_limits(self, db, p, built):
        if ledger_count(db, tx_types=[self.transaction_type],
                        meta={"customer_account_id": p.account_id,
                              "period": p.period},
                        exclude_reversed=True):
            raise business_rule("ALREADY_PAID", "TXN_4019",
                                f"Interest for {p.period} was already paid.")
        wallet = load_wallet(db, p.account_id)
        _, accrued, _, _ = self._compute(db, p, wallet)
        if str(accrued) != built.context["gross"]:
            raise ApiError(409, "CONFLICT", "TXN_4091",
                           "Accrued interest changed during processing; retry.")


register(InterestAccrualHandler())
register(InterestPayoutHandler())
