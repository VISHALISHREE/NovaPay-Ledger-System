"""Type 3: customer withdrawal (bank transfer)."""

from pydantic import Field

from src import config, integrations
from src.errors import business_rule
from src.services.transactions.base import (
    Amount, BasePayload, BuiltTransaction, Currency, TransactionHandler,
    register,
)
from src.services.transactions.common import (
    check_limit, daily_total, line, load_wallet, require_active,
    require_currency, require_owner, system_account_id,
)


class WithdrawalPayload(BasePayload):
    account_id: int
    amount: Amount
    currency: Currency
    beneficiary_verified: bool
    beneficiary_reference: str = Field(min_length=1, max_length=64)


class WithdrawalHandler(TransactionHandler):
    """Debit: Customer Deposit Liability / Credit: customer wallet (asset).

    The wallet balance check (no overdraft) is enforced atomically by
    post_transaction while the wallet row is locked.
    """

    transaction_type = "CUSTOMER_WITHDRAWAL"
    type_number = 3
    title = "Customer Withdrawal (Bank Transfer)"
    payload_model = WithdrawalPayload

    def build(self, db, p, actor):
        if not p.beneficiary_verified:
            raise business_rule("COMPLIANCE_REJECTED", "TXN_4004",
                                "Beneficiary must be verified.")

        wallet = load_wallet(db, p.account_id)
        require_owner(actor, wallet)
        require_active(wallet)
        require_currency(wallet, p.currency)
        check_limit(p.amount, config.MAX_WITHDRAWAL_PER_TXN,
                    "Withdrawal", p.currency)

        t = self.transaction_type
        entries = [
            line(system_account_id(db, "2001", p.currency), "DEBIT",
                 p.amount, p.currency, "Customer deposit liability reduced", t),
            line(wallet.id, "CREDIT", p.amount, p.currency,
                 "Bank transfer withdrawal", t,
                 beneficiary_reference=p.beneficiary_reference),
        ]
        return BuiltTransaction(
            entries, f"Bank withdrawal from wallet {wallet.id}")

    def finalize(self, db, p, built, journal_id):
        # Spec A10.4: the bank-transfer API sits behind a circuit breaker. The ledger journal id is the bank reference,
        # so a repeated call for the same payout is recognised by the bank. If the bank is unavailable this raises and the
        # whole posting rolls back (HTTP 503 + Retry-After); nothing is half-posted.
        integrations.initiate_bank_transfer(
            str(journal_id), p.amount, p.currency, p.beneficiary_reference)

    def check_limits(self, db, p, built):
        used = daily_total(db, p.account_id, (self.transaction_type,), "CREDIT")
        if used + p.amount > config.DAILY_WITHDRAWAL_LIMIT:
            raise business_rule(
                "LIMIT_EXCEEDED", "TXN_4003",
                f"Daily withdrawal limit of {p.currency} "
                f"{config.DAILY_WITHDRAWAL_LIMIT} would be exceeded.",
                {"limit": str(config.DAILY_WITHDRAWAL_LIMIT),
                 "used_today": str(used), "requested_amount": str(p.amount)})


register(WithdrawalHandler())
