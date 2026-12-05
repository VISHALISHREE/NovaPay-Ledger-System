"""Type 18: chargeback on a merchant payment.

A chargeback returns (part of) a merchant payment to the customer by mirroring
the payment's principal lines, plus a proportional share of the customer-paid
fee and tax (spec: "proportional fee reversal"), and optionally charges the
merchant a chargeback fee:

  principal c:  Dr wallet c / Cr 2001 c / Dr 2002 c / Cr 1010 c
  fee share:    Dr wallet f' / Cr SYS-1001 f' / Cr 2001 f' / Dr 4001 f'
  tax share:    same with Dr 2020
  merchant fee: Dr 2002 cf / Cr 4001 cf   (borne by the merchant)
"""

from decimal import Decimal
from uuid import UUID

from pydantic import Field

from app import config
from app.errors import ApiError, business_rule, not_found
from app.services.transactions.base import (
    Amount, BasePayload, BuiltTransaction, Currency, TransactionHandler,
    register,
)
from app.services.transactions.common import (
    advisory_lock, ledger_sum, line, quantize, require_privileged,
    system_account_id,
)
from sqlalchemy import text

PAYMENT_TYPES = ("MERCHANT_PAYMENT_QR", "MERCHANT_PAYMENT_ONLINE")


class ChargebackPayload(BasePayload):
    original_journal_id: UUID
    amount: Amount
    currency: Currency
    dispute_code: str = Field(pattern=r"^[A-Za-z0-9.\-]{2,10}$")
    evidence_reference: str = Field(min_length=1, max_length=128)
    arn: str = Field(pattern=r"^\d{23}$")


def original_components(db, journal_id) -> dict | None:
    """Principal/fee/tax of a merchant payment, read from its entries."""

    j = db.execute(text(
        "SELECT transaction_type, status FROM journal_transactions "
        "WHERE journal_id = :id"), {"id": journal_id}).first()
    if j is None:
        return None

    rows = db.execute(text("""
        SELECT account_id, entry_type, amount, currency, metadata
        FROM ledger_entries WHERE journal_id = :id ORDER BY chain_position
    """), {"id": journal_id}).all()

    out = {"type": j[0], "status": j[1], "wallet_id": None, "currency": None,
           "principal": Decimal(0), "fee": Decimal(0), "tax": Decimal(0),
           "arn": None, "merchant_id": None}
    for account_id, side, amount, cur, meta in rows:
        comp = meta.get("component")
        # The customer wallet is the FIRST principal credit; the 2002 payable
        # line carries the same component tag and must not overwrite it.
        if side == "CREDIT" and comp == "PRINCIPAL" and out["wallet_id"] is None:
            out["wallet_id"], out["currency"] = account_id, cur.strip()
            out["principal"] = amount
            out["merchant_id"] = meta.get("merchant_id")
            out["arn"] = meta.get("acquirer_reference_number")
        elif side == "CREDIT" and comp == "FEE" and account_id == out["wallet_id"]:
            out["fee"] += amount
        elif side == "CREDIT" and comp == "TAX" and account_id == out["wallet_id"]:
            out["tax"] += amount
    return out


class ChargebackHandler(TransactionHandler):
    transaction_type = "CHARGEBACK"
    type_number = 18
    title = "Chargeback"
    payload_model = ChargebackPayload

    def _consumed(self, db, original_id, wallet_id):
        return ledger_sum(
            db, account_id=wallet_id, entry_type="DEBIT",
            tx_types=[self.transaction_type], reference_id=original_id,
            meta={"component": "PRINCIPAL"}, exclude_reversed=True)

    def build(self, db, p, actor):
        require_privileged(actor, "Chargeback")
        orig = original_components(db, p.original_journal_id)
        if orig is None:
            raise not_found("TRANSACTION_NOT_FOUND",
                            "Original transaction not found.")
        if orig["type"] not in PAYMENT_TYPES or orig["wallet_id"] is None:
            raise business_rule("INVALID_ORIGINAL", "TXN_4044",
                                "Only merchant payments can be charged back.")
        if orig["status"] != "POSTED":
            raise business_rule("INVALID_ORIGINAL", "TXN_4044",
                                "Original transaction is not POSTED.")
        if p.currency != orig["currency"]:
            raise business_rule("ACCOUNT_INVALID", "TXN_4002",
                                "Currency differs from the original payment.")
        if orig["arn"] and orig["arn"] != p.arn:
            raise business_rule("ARN_MISMATCH", "TXN_4041",
                                "ARN does not match the original payment.")
        reversed_ = db.execute(text(
            "SELECT 1 FROM journal_transactions WHERE transaction_type="
            "'REVERSAL' AND status='POSTED' AND reference_id=:id"),
            {"id": p.original_journal_id}).first()
        if reversed_:
            raise business_rule("ALREADY_REVERSED", "TXN_4042",
                                "The original payment was already reversed.")

        original_id, cur, t = p.original_journal_id, orig["currency"], self.transaction_type
        share = p.amount / orig["principal"]
        fee_back = quantize(orig["fee"] * share)
        tax_back = quantize(orig["tax"] * share)
        wallet = orig["wallet_id"]

        def ln(acct, side, amt, text_, comp):
            e = line(acct, side, amt, cur, text_, t, component=comp,
                     dispute_code=p.dispute_code, arn=p.arn,
                     evidence_reference=p.evidence_reference,
                     merchant_id=orig["merchant_id"])
            e["reference_id"] = original_id
            return e

        entries = [
            ln(wallet, "DEBIT", p.amount, "Chargeback credited to customer", "PRINCIPAL"),
            ln(system_account_id(db, "2001", cur), "CREDIT", p.amount,
               "Customer liability increased", "PRINCIPAL"),
            ln(system_account_id(db, "2002", cur), "DEBIT", p.amount,
               "Merchant payable reduced", "PRINCIPAL"),
            ln(system_account_id(db, "1010", cur), "CREDIT", p.amount,
               "Settlement pending reduced", "PRINCIPAL"),
        ]
        for amount, code, comp in ((fee_back, "4001", "FEE"),
                                   (tax_back, "2020", "TAX")):
            if amount > 0:
                entries += [
                    ln(wallet, "DEBIT", amount, f"Proportional {comp.lower()} returned", comp),
                    ln(system_account_id(db, "1001", cur), "CREDIT", amount,
                       f"{comp.title()} returned from NovaPay funds", comp),
                    ln(system_account_id(db, "2001", cur), "CREDIT", amount,
                       "Customer liability increased", comp),
                    ln(system_account_id(db, code, cur), "DEBIT", amount,
                       f"{comp.title()} reversed", comp),
                ]
        cb_fee = quantize(config.CHARGEBACK_FEE)
        if cb_fee > 0:
            entries += [
                ln(system_account_id(db, "2002", cur), "DEBIT", cb_fee,
                   "Chargeback fee charged to merchant", "CHARGEBACK_FEE"),
                ln(system_account_id(db, "4001", cur), "CREDIT", cb_fee,
                   "Chargeback fee revenue", "CHARGEBACK_FEE"),
            ]
        return BuiltTransaction(
            entries, f"Chargeback {p.dispute_code} on {original_id}",
            reference_id=original_id, extra_lock_ids=[wallet],
            context={"wallet_id": wallet, "principal": str(orig["principal"])})

    def check_limits(self, db, p, built):
        advisory_lock(db, f"chargeback:{p.original_journal_id}")
        wallet = built.context["wallet_id"]
        remaining = (Decimal(built.context["principal"])
                     - self._consumed(db, p.original_journal_id, wallet))
        if p.amount > remaining:
            raise business_rule(
                "CHARGEBACK_EXCEEDS_ORIGINAL", "TXN_4043",
                "Chargeback exceeds the remaining original amount.",
                {"remaining": str(remaining), "requested": str(p.amount)})


register(ChargebackHandler())
