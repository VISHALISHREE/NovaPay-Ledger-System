"""Types 5 and 6: merchant payments (QR, online).

Entries (ADR-006). For a payment of A to a merchant with fee F and tax T, all
charged to the customer:
  third_party_payment_lines(A)        Cr wallet / Dr 2001 / Cr 2002 / Dr 1010
  charge_lines(F, credit 4001)        Cr wallet / Dr SYS-1001 / Dr 2001 / Cr 4001
  charge_lines(T, credit 2020)        ... Cr 2020 (tax collected, owed to the state)
Online payments add the gateway cost: Dr 5001 / Cr 2002.
"""

from datetime import datetime, timezone

from pydantic import Field, field_validator

from app import config, integrations
from app.errors import business_rule, not_found
from app.services.transactions.base import (
    Amount, BasePayload, BuiltTransaction, Currency, NonNegativeAmount,
    TransactionHandler, register,
)
from decimal import Decimal

from app.services.transactions.common import (
    charge_lines, check_limit, fetch_one, line, load_wallet, quantize,
    require_active, require_currency, require_owner, system_account_id,
    third_party_payment_lines,
)


class QRPaymentPayload(BasePayload):
    account_id: int
    merchant_id: str = Field(min_length=1, max_length=40)
    amount: Amount
    currency: Currency
    merchant_reference: str | None = Field(default=None, max_length=64)


class OnlinePaymentPayload(QRPaymentPayload):
    session_id: str = Field(min_length=1, max_length=64)
    session_expires_at: datetime
    gateway_fee: NonNegativeAmount = Decimal("0")
    acquirer_reference_number: str | None = Field(
        default=None, pattern=r"^\d{23}$")

    @field_validator("session_expires_at")
    @classmethod
    def _tz_required(cls, v):
        if v.tzinfo is None:
            raise ValueError("session_expires_at must include a timezone.")
        return v


def _validate_merchant(db, merchant_id):
    merchant = fetch_one(
        db, "SELECT merchant_id, mcc, status FROM merchants "
            "WHERE merchant_id = :m", m=merchant_id)
    if merchant is None:
        raise not_found("MERCHANT_NOT_FOUND",
                        f"Merchant {merchant_id} does not exist.",
                        {"merchant_id": merchant_id})
    if merchant["status"] != "ACTIVE":
        raise business_rule("MERCHANT_INACTIVE", "TXN_4008",
                            f"Merchant {merchant_id} is {merchant['status']}.",
                            {"merchant_id": merchant_id})
    if merchant["mcc"].strip() in config.BLOCKED_MCCS:
        raise business_rule("MCC_NOT_PERMITTED", "TXN_4009",
                            f"Merchant category {merchant['mcc'].strip()} "
                            f"is not permitted.",
                            {"merchant_id": merchant_id})
    return merchant


class _MerchantPaymentBase(TransactionHandler):
    def _entries(self, db, p, wallet, extra_meta):
        t = self.transaction_type
        meta = {"merchant_id": p.merchant_id, **extra_meta}
        entries = third_party_payment_lines(
            db, wallet.id, p.amount, p.currency, t,
            f"Payment to {p.merchant_id}", **meta)

        fee = quantize(p.amount * config.MERCHANT_FEE_RATE)
        tax = quantize(p.amount * config.MERCHANT_TCS_RATE)
        if fee > 0:
            entries += charge_lines(db, wallet.id, fee, p.currency, t,
                                    "Merchant payment", "4001", "FEE")
        if tax > 0:
            entries += charge_lines(db, wallet.id, tax, p.currency, t,
                                    "Merchant payment", "2020", "TAX")
        return entries, fee, tax

    def _wallet(self, db, p, actor):
        wallet = load_wallet(db, p.account_id)
        require_owner(actor, wallet)
        require_active(wallet)
        require_currency(wallet, p.currency)
        check_limit(p.amount, config.MAX_MERCHANT_PAYMENT_PER_TXN,
                    "Payment", p.currency)
        return wallet


class MerchantQRHandler(_MerchantPaymentBase):
    transaction_type = "MERCHANT_PAYMENT_QR"
    type_number = 5
    title = "Merchant Payment (QR)"
    payload_model = QRPaymentPayload

    def build(self, db, p, actor):
        _validate_merchant(db, p.merchant_id)
        wallet = self._wallet(db, p, actor)
        entries, fee, tax = self._entries(
            db, p, wallet, {"merchant_reference": p.merchant_reference})
        return BuiltTransaction(
            entries, f"QR payment from wallet {wallet.id} to {p.merchant_id}",
            context={"fee": str(fee), "tax": str(tax)})


class MerchantOnlineHandler(_MerchantPaymentBase):
    transaction_type = "MERCHANT_PAYMENT_ONLINE"
    type_number = 6
    title = "Merchant Payment (Online)"
    payload_model = OnlinePaymentPayload
    queue_on_unavailable = "payment-gateway"      # gateway down -> queue for retry (spec A10.5)

    def build(self, db, p, actor):
        if p.session_expires_at <= datetime.now(timezone.utc):
            raise business_rule(
                "SESSION_EXPIRED", "TXN_4011",
                "The payment page session has expired.",
                {"session_id": p.session_id})
        if p.gateway_fee >= p.amount:
            raise business_rule("VALIDATION_ERROR", "TXN_4220",
                                "Gateway fee must be less than the payment.")
        _validate_merchant(db, p.merchant_id)
        wallet = self._wallet(db, p, actor)
        auth = integrations.authorize_card(
            None, p.amount, p.currency, f"{p.session_id}-{p.account_id}")
        if auth["response_code"] not in config.APPROVED_GATEWAY_CODES:
            raise business_rule("GATEWAY_DECLINED", "TXN_4006",
                                f"Gateway response {auth['response_code']} is not approved.",
                                {"gateway_response_code": auth["response_code"]})
        entries, fee, tax = self._entries(
            db, p, wallet,
            {"merchant_reference": p.merchant_reference,
             "payment_gateway_reference": auth.get("gateway_reference"),
             "payment_session_id": p.session_id,
             "acquirer_reference_number": p.acquirer_reference_number})

        if p.gateway_fee > 0:
            t = self.transaction_type
            entries += [
                line(system_account_id(db, "5001", p.currency), "DEBIT",
                     p.gateway_fee, p.currency, "Payment gateway fee", t,
                     component="GATEWAY"),
                line(system_account_id(db, "2002", p.currency), "CREDIT",
                     p.gateway_fee, p.currency, "Gateway fee payable", t,
                     component="GATEWAY"),
            ]
        return BuiltTransaction(
            entries,
            f"Online payment from wallet {wallet.id} to {p.merchant_id}",
            context={"fee": str(fee), "tax": str(tax)})


register(MerchantQRHandler())
register(MerchantOnlineHandler())
