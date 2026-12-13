"""Types 1 and 2: customer deposits (bank transfer, card)."""

from decimal import Decimal
from typing import Literal

from pydantic import Field

import hashlib

from src import integrations
from src import config
from src.errors import business_rule
from src.services.transactions.base import (
    Amount, BasePayload, BuiltTransaction, Currency, NonNegativeAmount,
    TransactionHandler, register,
)
from src.services.transactions.common import (
    check_limit, daily_total, line, load_wallet, require_active,
    require_currency, system_account_id,
)

DEPOSIT_TYPES = ("CUSTOMER_DEPOSIT", "CUSTOMER_DEPOSIT_CARD")


def _check_daily(db, wallet_id, amount, currency):
    used = daily_total(db, wallet_id, DEPOSIT_TYPES, "DEBIT")
    if used + amount > config.DAILY_DEPOSIT_LIMIT:
        raise business_rule(
            "LIMIT_EXCEEDED", "TXN_4003",
            f"Daily deposit limit of {currency} {config.DAILY_DEPOSIT_LIMIT} "
            f"would be exceeded.",
            {"limit": str(config.DAILY_DEPOSIT_LIMIT),
             "used_today": str(used), "requested_amount": str(amount)},
        )


class BankDepositPayload(BasePayload):
    account_id: int
    amount: Amount
    currency: Currency
    kyc_verified: bool
    aml_screening: Literal["CLEAR", "REVIEW", "BLOCK"]
    bank_reference: str | None = Field(default=None, max_length=64)


class BankDepositHandler(TransactionHandler):
    """Debit: customer wallet (asset) / Credit: Customer Deposit Liability."""

    transaction_type = "CUSTOMER_DEPOSIT"
    type_number = 1
    title = "Customer Deposit (Bank Transfer)"
    payload_model = BankDepositPayload

    def build(self, db, p, actor):
        if not p.kyc_verified:
            raise business_rule("COMPLIANCE_REJECTED", "TXN_4004",
                                "KYC verification is required for deposits.")
        if p.aml_screening != "CLEAR":
            raise business_rule("COMPLIANCE_REJECTED", "TXN_4004",
                                f"AML screening result is {p.aml_screening}.")

        wallet = load_wallet(db, p.account_id)
        require_active(wallet)
        require_currency(wallet, p.currency)
        check_limit(p.amount, config.MAX_DEPOSIT_PER_TXN,
                    "Deposit", p.currency)

        entries = [
            line(wallet.id, "DEBIT", p.amount, p.currency,
                 "Bank transfer deposit", self.transaction_type,
                 bank_reference=p.bank_reference),
            line(system_account_id(db, "2001", p.currency), "CREDIT",
                 p.amount, p.currency, "Customer deposit liability",
                 self.transaction_type),
        ]
        return BuiltTransaction(
            entries, f"Bank transfer deposit to wallet {wallet.id}")

    def check_limits(self, db, p, built):
        _check_daily(db, p.account_id, p.amount, p.currency)


class CardDepositPayload(BasePayload):
    account_id: int
    amount: Amount
    currency: Currency
    kyc_verified: bool
    three_ds_authenticated: bool
    # None = ask the payment gateway (through its circuit breaker). A value = the response the caller already holds.
    gateway_response_code: str | None = Field(default=None, max_length=10)
    card_token: str | None = Field(default=None, max_length=64)
    gateway_fee: NonNegativeAmount = Decimal("0")
    gateway_reference: str | None = Field(default=None, max_length=64)


class CardDepositHandler(TransactionHandler):
    """Deposit as type 1, plus Debit: Gateway Fee Expense / Credit: Payable."""

    transaction_type = "CUSTOMER_DEPOSIT_CARD"
    type_number = 2
    title = "Customer Deposit (Card)"
    payload_model = CardDepositPayload
    queue_on_unavailable = "payment-gateway"      # gateway down -> queue for retry (spec A10.5)

    def build(self, db, p, actor):
        if not p.kyc_verified:
            raise business_rule("COMPLIANCE_REJECTED", "TXN_4004",
                                "KYC verification is required for deposits.")
        if not p.three_ds_authenticated:
            raise business_rule("COMPLIANCE_REJECTED", "TXN_4004",
                                "3-D Secure authentication is required.")
        code, gateway_reference = p.gateway_response_code, p.gateway_reference
        if code is None:
            auth = integrations.authorize_card(
                p.card_token, p.amount, p.currency,
                hashlib.sha256(p.model_dump_json().encode()).hexdigest()[:24])
            code = auth["response_code"]
            gateway_reference = gateway_reference or auth.get("gateway_reference")
        if code not in config.APPROVED_GATEWAY_CODES:
            raise business_rule(
                "GATEWAY_DECLINED", "TXN_4006",
                f"Gateway response {code} is not approved.",
                {"gateway_response_code": code})
        if p.gateway_fee >= p.amount:
            raise business_rule("VALIDATION_ERROR", "TXN_4220",
                                "Gateway fee must be less than the deposit.")

        wallet = load_wallet(db, p.account_id)
        require_active(wallet)
        require_currency(wallet, p.currency)
        check_limit(p.amount, config.MAX_DEPOSIT_PER_TXN,
                    "Deposit", p.currency)

        t = self.transaction_type
        entries = [
            line(wallet.id, "DEBIT", p.amount, p.currency,
                 "Card deposit", t, gateway_reference=gateway_reference),
            line(system_account_id(db, "2001", p.currency), "CREDIT",
                 p.amount, p.currency, "Customer deposit liability", t),
        ]
        if p.gateway_fee > 0:
            entries += [
                line(system_account_id(db, "5001", p.currency), "DEBIT",
                     p.gateway_fee, p.currency, "Payment gateway fee", t),
                line(system_account_id(db, "2002", p.currency), "CREDIT",
                     p.gateway_fee, p.currency,
                     "Gateway fee payable", t),
            ]
        return BuiltTransaction(
            entries, f"Card deposit to wallet {wallet.id}")

    def check_limits(self, db, p, built):
        _check_daily(db, p.account_id, p.amount, p.currency)


register(BankDepositHandler())
register(CardDepositHandler())
