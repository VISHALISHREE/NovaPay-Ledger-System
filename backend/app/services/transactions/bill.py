"""Type 7: bill payment (biller settlement + convenience fee)."""

from datetime import date

from pydantic import Field

from app import config
from app.errors import business_rule, not_found
from app.services.transactions.base import (
    Amount, BasePayload, BuiltTransaction, Currency, TransactionHandler,
    register,
)
from app.services.transactions.common import (
    advisory_lock, charge_lines, check_limit, fetch_one, ledger_count,
    load_wallet, require_active, require_currency, require_owner, today_utc,
    third_party_payment_lines,
)


class BillPaymentPayload(BasePayload):
    account_id: int
    biller_id: str = Field(min_length=1, max_length=40)
    bill_reference: str = Field(min_length=1, max_length=64)
    amount: Amount
    currency: Currency
    due_date: date


class BillPaymentHandler(TransactionHandler):
    transaction_type = "BILL_PAYMENT"
    type_number = 7
    title = "Bill Payment"
    payload_model = BillPaymentPayload

    def build(self, db, p, actor):
        biller = fetch_one(
            db, "SELECT biller_id, status, convenience_fee FROM billers "
                "WHERE biller_id = :b", b=p.biller_id)
        if biller is None:
            raise not_found("BILLER_NOT_FOUND",
                            f"Biller {p.biller_id} does not exist.")
        if biller["status"] != "ACTIVE":
            raise business_rule("BILLER_INACTIVE", "TXN_4012",
                                f"Biller {p.biller_id} is {biller['status']}.")
        if p.due_date < today_utc():
            raise business_rule(
                "BILL_OVERDUE", "TXN_4013",
                f"Bill {p.bill_reference} was due on {p.due_date}.",
                {"due_date": p.due_date.isoformat()})

        wallet = load_wallet(db, p.account_id)
        require_owner(actor, wallet)
        require_active(wallet)
        require_currency(wallet, p.currency)
        check_limit(p.amount, config.MAX_MERCHANT_PAYMENT_PER_TXN,
                    "Bill payment", p.currency)

        t = self.transaction_type
        entries = third_party_payment_lines(
            db, wallet.id, p.amount, p.currency, t,
            f"Bill {p.bill_reference}", biller_id=p.biller_id,
            bill_reference=p.bill_reference)
        fee = biller["convenience_fee"]
        if fee > 0:
            entries += charge_lines(db, wallet.id, fee, p.currency, t,
                                    "Bill payment", "4001", "CONVENIENCE_FEE")
        return BuiltTransaction(
            entries, f"Bill payment {p.bill_reference} to {p.biller_id}",
            context={"fee": str(fee)})

    def check_limits(self, db, p, built):
        # A bill can be paid once, regardless of which wallet pays it.
        advisory_lock(db, f"bill:{p.biller_id}:{p.bill_reference}")
        if ledger_count(db, tx_types=[self.transaction_type],
                        meta={"biller_id": p.biller_id,
                              "bill_reference": p.bill_reference},
                        exclude_reversed=True):
            raise business_rule(
                "BILL_ALREADY_PAID", "TXN_4014",
                f"Bill {p.bill_reference} has already been paid.")


register(BillPaymentHandler())
