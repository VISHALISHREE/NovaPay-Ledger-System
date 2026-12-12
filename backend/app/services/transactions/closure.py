"""Type 20: account closure sweep.

Sweeps the full remaining wallet balance to the customer's bank and closes the
wallet in the same database transaction (via the finalize hook):
  Dr 2001 B / Cr wallet B     (same economics as a withdrawal)
Spec prints "Credit: Bank Transfer"; in this model the wallet *is* the cash
attributed to the customer, so cash leaving is already the wallet credit and a
second credit to 1040 would double count the asset.
Preconditions ("all pending settled; no active loans; final statement"):
no outstanding loan, no unpaid accrued interest, wallet ACTIVE, balance > 0,
and the final statement acknowledged.
"""

from decimal import Decimal

from pydantic import Field
from sqlalchemy import text

from app import integrations
from app.errors import ApiError, business_rule, retryable_conflict
from app.services.transactions.base import (
    BasePayload, BuiltTransaction, Currency, TransactionHandler, register,
)
from app.services.transactions.common import (
    balance_as_of, line, load_wallet, require_active, require_currency,
    require_owner, system_account_id,
)
from app.services.transactions.interest import accrued_interest
from datetime import datetime, timezone


class ClosurePayload(BasePayload):
    account_id: int
    currency: Currency
    beneficiary_verified: bool
    beneficiary_reference: str = Field(min_length=1, max_length=64)
    final_statement_acknowledged: bool


def _outstanding_loan(db, wallet_id):
    """The journal id of the wallet's loan that still has principal outstanding, or None.

    Written to stay fast on the PARTITIONED ledger (migration 030): the loan's receivable account (1020) is filtered by account_id first
    (index), the candidates are materialised, and only then is the repaid principal summed per candidate. The earlier form joined
    journals to every ledger partition and evaluated a correlated sub-select per row (seconds on a 17,000-entry ledger)."""
    currency = db.execute(text("SELECT trim(currency) FROM financial_accounts WHERE id = :w"), {"w": wallet_id}).scalar()
    if currency is None:
        return None
    receivable = system_account_id(db, "1020", currency)
    row = db.execute(text("""
        WITH cand AS MATERIALIZED (
            SELECT l.journal_id, l.amount FROM ledger_entries l
            JOIN journal_transactions j ON j.journal_id = l.journal_id
            WHERE l.account_id = :acct AND l.entry_type = 'DEBIT'
              AND l.metadata->>'customer_account_id' = :w AND l.metadata->>'component' = 'LOAN_PRINCIPAL'
              AND j.transaction_type = 'LOAN_DISBURSEMENT' AND j.status = 'POSTED'
              AND NOT EXISTS (SELECT 1 FROM journal_transactions r
                   WHERE r.transaction_type = 'REVERSAL' AND r.status = 'POSTED' AND r.reference_id = l.journal_id))
        SELECT cand.journal_id FROM cand
        WHERE cand.amount > COALESCE((SELECT SUM(c.amount) FROM ledger_entries c
               JOIN journal_transactions cj ON cj.journal_id = c.journal_id
               WHERE c.account_id = :acct AND c.entry_type = 'CREDIT' AND c.reference_id = cand.journal_id
                 AND c.metadata->>'component' = 'PRINCIPAL'
                 AND cj.transaction_type = 'LOAN_EMI_PAYMENT' AND cj.status = 'POSTED'
                 AND NOT EXISTS (SELECT 1 FROM journal_transactions rr
                      WHERE rr.transaction_type = 'REVERSAL' AND rr.status = 'POSTED'
                      AND rr.reference_id = cj.journal_id)), 0)
    """), {"w": str(wallet_id), "acct": receivable}).first()
    return row[0] if row else None


class AccountClosureHandler(TransactionHandler):
    transaction_type = "ACCOUNT_CLOSURE_SWEEP"
    type_number = 20
    title = "Account Closure Sweep"
    payload_model = ClosurePayload

    def _balance(self, db, wallet):
        return balance_as_of(db, wallet.id, datetime.now(timezone.utc))

    def build(self, db, p, actor):
        if not p.beneficiary_verified:
            raise business_rule("COMPLIANCE_REJECTED", "TXN_4004",
                                "Beneficiary must be verified.")
        if not p.final_statement_acknowledged:
            raise business_rule("COMPLIANCE_REJECTED", "TXN_4004",
                                "The final statement must be acknowledged.")
        wallet = load_wallet(db, p.account_id)
        require_owner(actor, wallet)
        require_active(wallet, allow_closing=True)
        require_currency(wallet, p.currency)

        self._preconditions(db, wallet, p.currency)
        balance = self._balance(db, wallet)
        if balance <= 0:
            raise business_rule("NOTHING_TO_SWEEP", "TXN_4050",
                                "The wallet has no balance to sweep.")

        t = self.transaction_type
        meta = {"beneficiary_reference": p.beneficiary_reference,
                "swept_balance": str(balance)}
        entries = [
            line(system_account_id(db, "2001", p.currency), "DEBIT", balance,
                 p.currency, "Customer deposit liability settled", t, **meta),
            line(wallet.id, "CREDIT", balance, p.currency,
                 "Closing balance swept to bank", t, **meta),
        ]
        return BuiltTransaction(
            entries, f"Closure sweep of wallet {wallet.id}",
            context={"balance": str(balance)})

    def _preconditions(self, db, wallet, currency):
        loan = _outstanding_loan(db, wallet.id)
        if loan:
            raise business_rule("ACTIVE_LOAN_EXISTS", "TXN_4031",
                                "The account has an outstanding loan.",
                                {"loan_id": str(loan)})
        accrued = accrued_interest(db, wallet.id, currency)
        if accrued > 0:
            raise business_rule(
                "PENDING_SETTLEMENT", "TXN_4051",
                "Accrued interest must be paid out before closure.",
                {"accrued_interest": str(accrued)})

    def check_limits(self, db, p, built):
        wallet = load_wallet(db, p.account_id)
        self._preconditions(db, wallet, p.currency)
        if self._balance(db, wallet) != Decimal(built.context["balance"]):
            raise retryable_conflict("Balance changed during processing; retry.")

    def finalize(self, db, p, built, journal_id):
        integrations.initiate_bank_transfer(
            str(journal_id), Decimal(built.context["balance"]), p.currency, p.beneficiary_reference)
        db.execute(text("UPDATE financial_accounts SET status='CLOSED', closed_at = now() "
                        "WHERE id = :a"), {"a": p.account_id})


register(AccountClosureHandler())
