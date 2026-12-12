"""Types 13 and 14: loan disbursement and EMI payment.

There is no mutable "loans" table. A loan IS its disbursement journal: the
terms are recorded in the metadata of the immutable 1020 line, the outstanding
principal is  debits - credits  of account 1020 for that loan, and the EMI
schedule is recomputed deterministically (annuity formula).

Spec prints "Credit: Loan Liability" for disbursement. For the lender the
loan is a RECEIVABLE (1020 Loan Receivable, ASSET); 2030 is therefore not
used. Disbursement of principal P with processing fee F (net N = P - F):
  Dr 1020 P                    receivable created
  Dr wallet N / Cr SYS-1001 N  net proceeds reach the customer's wallet
  Cr 2001 N                    customer liability up by the net proceeds
  Cr 4001 F                    processing fee recognised (deducted from proceeds)
EMI (principal p, interest i, penalty f, total T = p + i + f):
  Cr wallet T / Dr SYS-1001 T / Dr 2001 T / Cr 1020 p / Cr 4002 (i + f)
"""

from datetime import date
from decimal import Decimal, getcontext
from uuid import UUID

from pydantic import Field, field_validator

from app import config
from app.errors import ApiError, business_rule, retryable_conflict, not_found
from app.services.transactions.base import (
    Amount, BasePayload, BuiltTransaction, Currency, TransactionHandler,
    register, _reject_float,
)
from app.services.transactions.common import (
    add_months, check_limit, fetch_one, ledger_count, ledger_sum, line,
    load_wallet, quantize, require_active, require_currency, require_owner,
    system_account_id, today_utc,
)
from sqlalchemy import text

getcontext().prec = 40
TWELVE = Decimal(12)


def compute_emi(principal: Decimal, annual_rate: Decimal, months: int) -> Decimal:
    r = annual_rate / TWELVE
    if r == 0:
        return quantize(principal / months)
    factor = (1 + r) ** months
    return quantize(principal * r * factor / (factor - 1))


class DisbursementPayload(BasePayload):
    account_id: int
    principal: Amount
    currency: Currency
    annual_rate: Decimal = Field(gt=0, le=Decimal("0.5"))
    tenor_months: int = Field(ge=1, le=360)
    credit_score: int = Field(ge=300, le=900)
    sanction_letter_ref: str = Field(min_length=1, max_length=64)

    @field_validator("annual_rate", mode="before")
    @classmethod
    def _no_float(cls, v):
        return _reject_float(v)


def plan_catchup(loan, pay_date, prepayment):
    """Pure schedule arithmetic for scenario 3. Every installment k that fell due on or before `pay_date` and is unpaid is
    paid in order: interest_k = outstanding * annual_rate / 12, principal_k = EMI - interest_k (the last installment clears
    the balance), penalty_k = EMI * penalty_rate * days_overdue / 365 (simple interest on the overdue EMI). The prepayment
    then reduces the principal and the EMI is recomputed for the remaining tenure."""
    emi, rate, tenor = loan["emi"], loan["annual_rate"], loan["tenor_months"]
    k0 = loan["installments_paid"] + 1
    outstanding = loan["outstanding"]
    rows, k = [], k0
    while k <= tenor and add_months(loan["disbursed_on"], k) <= pay_date and outstanding > 0:
        due = add_months(loan["disbursed_on"], k)
        interest = quantize(outstanding * rate / TWELVE)
        principal = emi - interest
        if k >= tenor or principal >= outstanding:
            principal = outstanding
        principal = max(principal, Decimal("0"))
        days = (pay_date - due).days
        penalty = quantize(emi * config.LOAN_PENALTY_ANNUAL_RATE * Decimal(days) / Decimal(365))
        rows.append({"installment": k, "due_date": due.isoformat(), "days_overdue": days, "emi": str(emi),
                     "opening_balance": str(outstanding), "interest": str(interest), "principal": str(principal),
                     "penalty": str(penalty)})
        outstanding -= principal
        k += 1
    if not rows:
        raise business_rule("NO_OVERDUE_INSTALLMENTS", "TXN_4035", "The loan has no overdue installments as of the payment date.",
                            {"next_due_date": add_months(loan["disbursed_on"], k0).isoformat()})
    if prepayment > outstanding:
        raise business_rule("PREPAYMENT_EXCEEDS_OUTSTANDING", "TXN_4033", "Prepayment exceeds the outstanding principal.",
                            {"maximum_prepayment": str(outstanding)})
    penalty_total = sum((Decimal(r["penalty"]) for r in rows), Decimal(0))
    interest_total = sum((Decimal(r["interest"]) for r in rows), Decimal(0))
    principal_total = sum((Decimal(r["principal"]) for r in rows), Decimal(0))
    paid_through = rows[-1]["installment"]
    outstanding_after = outstanding - prepayment
    remaining = tenor - paid_through
    revised = compute_emi(outstanding_after, rate, remaining) if remaining > 0 and outstanding_after > 0 else Decimal(0)
    return {"loan": loan, "installments": len(rows), "first_installment": k0, "breakdown": rows,
            "penalty": penalty_total, "interest": interest_total, "scheduled_principal": principal_total,
            "total": penalty_total + interest_total + principal_total + prepayment,
            "outstanding_after": outstanding_after, "remaining_tenure": remaining, "revised_emi": revised,
            "next_emi_date": (add_months(loan["disbursed_on"], paid_through + 1).isoformat() if remaining > 0 and outstanding_after > 0 else None)}


def loan_summary(db, loan_id, as_of=None):
    """Loan account view derived from the ledger: outstanding, EMI in force, remaining tenure, next EMI date, overdue count."""
    loan = loan_state(db, loan_id)
    if loan is None:
        return None
    as_of = as_of or today_utc()
    paid = loan["installments_paid"]
    remaining = loan["tenor_months"] - paid
    overdue = 0
    while paid + overdue + 1 <= loan["tenor_months"] and add_months(loan["disbursed_on"], paid + overdue + 1) <= as_of:
        overdue += 1
    closed = loan["outstanding"] <= 0 or loan["status"] != "POSTED"
    return {"loan_id": str(loan_id), "status": "CLOSED" if closed else "ACTIVE", "ledger_status": loan["status"],
            "customer_account_id": loan["customer_account_id"], "currency": loan["currency"],
            "principal": str(loan["principal"]), "annual_rate": str(loan["annual_rate"]), "tenor_months": loan["tenor_months"],
            "outstanding_balance": str(loan["outstanding"]), "installments_paid": paid,
            "remaining_tenure": 0 if closed else max(remaining, 0),
            "emi": str(loan["emi"]), "original_emi": str(loan["original_emi"]),
            "next_emi_date": (None if closed or remaining <= 0 else add_months(loan["disbursed_on"], paid + 1).isoformat()),
            "overdue_installments": 0 if closed else overdue, "as_of": as_of.isoformat()}


def loan_state(db, loan_id) -> dict | None:
    """Terms + outstanding principal of a loan, from the ledger."""

    row = fetch_one(db, """
        SELECT l.journal_id, l.metadata, l.amount, l.effective_date,
               j.status
        FROM ledger_entries l
        JOIN journal_transactions j ON j.journal_id = l.journal_id
        WHERE l.journal_id = :id AND j.transaction_type = 'LOAN_DISBURSEMENT'
          AND l.metadata->>'component' = 'LOAN_PRINCIPAL'
    """, id=loan_id)
    if row is None:
        return None

    meta = row["metadata"]
    receivable = system_account_id(db, "1020", meta["loan_currency"])
    repaid = ledger_sum(db, account_id=receivable, entry_type="CREDIT",
                        tx_types=["LOAN_EMI_PAYMENT"], reference_id=loan_id,
                        exclude_reversed=True)
    # installments paid = one per EMI journal, or several when an overdue catch-up journal paid more than one
    paid_count = int(db.execute(text("""
        SELECT COALESCE(SUM(n), 0) FROM (
            SELECT j.journal_id, MAX(COALESCE((l.metadata->>'installments_in_payment')::int, 1)) AS n
            FROM ledger_entries l JOIN journal_transactions j ON j.journal_id = l.journal_id
            WHERE j.transaction_type = 'LOAN_EMI_PAYMENT' AND j.status = 'POSTED'
              AND l.metadata->>'loan_id' = :id AND l.metadata->>'component' = 'EMI_TOTAL'
              AND NOT EXISTS (SELECT 1 FROM journal_transactions r WHERE r.transaction_type = 'REVERSAL'
                              AND r.status = 'POSTED' AND r.reference_id = j.journal_id)
            GROUP BY j.journal_id) x"""), {"id": str(loan_id)}).scalar_one())
    # the EMI in force: the revised EMI recorded by the latest non-reversed catch-up/prepayment journal, else the original
    revised = db.execute(text("""
        SELECT l.metadata->>'revised_emi' FROM ledger_entries l JOIN journal_transactions j ON j.journal_id = l.journal_id
        WHERE j.transaction_type = 'LOAN_EMI_PAYMENT' AND j.status = 'POSTED' AND l.metadata->>'loan_id' = :id
          AND l.metadata->>'component' = 'EMI_TOTAL' AND l.metadata ? 'revised_emi'
          AND NOT EXISTS (SELECT 1 FROM journal_transactions r WHERE r.transaction_type = 'REVERSAL'
                          AND r.status = 'POSTED' AND r.reference_id = j.journal_id)
        ORDER BY l.chain_position DESC LIMIT 1"""), {"id": str(loan_id)}).scalar()
    reversed_ = db.execute(text(
        "SELECT 1 FROM journal_transactions WHERE transaction_type='REVERSAL' "
        "AND status='POSTED' AND reference_id=:id"), {"id": loan_id}).first()

    return {
        "loan_id": loan_id,
        "status": "REVERSED" if reversed_ else row["status"],
        "principal": row["amount"],
        "customer_account_id": int(meta["customer_account_id"]),
        "annual_rate": Decimal(meta["annual_rate"]),
        "tenor_months": int(meta["tenor_months"]),
        "emi": Decimal(revised) if revised else Decimal(meta["emi"]),
        "original_emi": Decimal(meta["emi"]),
        "currency": meta["loan_currency"],
        "disbursed_on": row["effective_date"].date(),
        "outstanding": row["amount"] - repaid,
        "installments_paid": paid_count,
    }


class LoanDisbursementHandler(TransactionHandler):
    transaction_type = "LOAN_DISBURSEMENT"
    type_number = 13
    title = "Loan Disbursement"
    payload_model = DisbursementPayload

    def build(self, db, p, actor):
        if p.credit_score < config.MIN_CREDIT_SCORE:
            raise business_rule(
                "CREDIT_SCORE_TOO_LOW", "TXN_4034",
                f"Credit score {p.credit_score} is below the minimum "
                f"{config.MIN_CREDIT_SCORE}.")
        check_limit(p.principal, config.MAX_LOAN_PRINCIPAL, "Loan", p.currency)

        wallet = load_wallet(db, p.account_id)
        require_active(wallet)
        require_currency(wallet, p.currency)

        fee = quantize(p.principal * config.LOAN_PROCESSING_FEE_RATE)
        net = p.principal - fee
        if net <= 0:
            raise business_rule("VALIDATION_ERROR", "TXN_4220",
                                "Processing fee exceeds the principal.")
        emi = compute_emi(p.principal, p.annual_rate, p.tenor_months)

        cur, t = p.currency, self.transaction_type
        meta = {"customer_account_id": str(wallet.id)}
        entries = [
            line(system_account_id(db, "1020", cur), "DEBIT", p.principal, cur,
                 "Loan receivable created", t,
                 component="LOAN_PRINCIPAL", loan_currency=cur,
                 annual_rate=str(p.annual_rate), tenor_months=p.tenor_months,
                 emi=str(emi), sanction_letter_ref=p.sanction_letter_ref,
                 credit_score=p.credit_score, **meta),
            line(wallet.id, "DEBIT", net, cur, "Loan proceeds credited", t,
                 component="PROCEEDS", **meta),
            line(system_account_id(db, "1001", cur), "CREDIT", net, cur,
                 "Loan funded from NovaPay funds", t, component="PROCEEDS"),
            line(system_account_id(db, "2001", cur), "CREDIT", net, cur,
                 "Customer liability increased by net proceeds", t,
                 component="PROCEEDS"),
        ]
        if fee > 0:
            entries.append(line(
                system_account_id(db, "4001", cur), "CREDIT", fee, cur,
                "Loan processing fee", t, component="PROCESSING_FEE"))
        return BuiltTransaction(
            entries, f"Loan disbursement {p.sanction_letter_ref} to wallet "
                     f"{wallet.id}",
            context={"emi": str(emi), "fee": str(fee)},
            extra_lock_ids=[wallet.id])

    def check_limits(self, db, p, built):
        # One active loan per wallet; wallet is locked, so this is race-free.
        receivable = system_account_id(db, "1020", p.currency)
        active = db.execute(text("""
            SELECT d.journal_id FROM ledger_entries d
            JOIN journal_transactions j ON j.journal_id = d.journal_id
            WHERE d.account_id = :acct AND d.entry_type = 'DEBIT'
              AND j.transaction_type = 'LOAN_DISBURSEMENT' AND j.status='POSTED'
              AND d.metadata->>'customer_account_id' = :w
              AND NOT EXISTS (SELECT 1 FROM journal_transactions r
                   WHERE r.transaction_type='REVERSAL' AND r.status='POSTED'
                   AND r.reference_id = d.journal_id)
              AND d.amount > COALESCE((SELECT SUM(c.amount) FROM ledger_entries c
                   JOIN journal_transactions cj ON cj.journal_id=c.journal_id
                   WHERE c.account_id=:acct AND c.entry_type='CREDIT'
                   AND c.reference_id=d.journal_id AND cj.status='POSTED'
                   AND cj.transaction_type='LOAN_EMI_PAYMENT'
                   AND NOT EXISTS (SELECT 1 FROM journal_transactions rr
                        WHERE rr.transaction_type='REVERSAL' AND rr.status='POSTED'
                        AND rr.reference_id = cj.journal_id)), 0)
        """), {"acct": receivable, "w": str(p.account_id)}).first()
        if active:
            raise business_rule(
                "ACTIVE_LOAN_EXISTS", "TXN_4031",
                "The account already has an active loan.",
                {"loan_id": str(active[0])})


class EMIPayload(BasePayload):
    loan_id: UUID
    account_id: int
    payment_date: date | None = None
    prepayment: Decimal = Decimal("0")
    # Catch-up mode (spec B6 scenario 3): pay EVERY overdue installment as of payment_date in one journal, with penalty
    # interest, regular interest, principal and (optionally) a prepayment on SEPARATE ledger lines, then recompute the
    # remaining schedule (revised EMI) for the reduced principal.
    pay_overdue: bool = False

    @field_validator("prepayment", mode="before")
    @classmethod
    def _no_float(cls, v):
        return _reject_float(v)


class LoanEMIHandler(TransactionHandler):
    transaction_type = "LOAN_EMI_PAYMENT"
    type_number = 14
    title = "Loan EMI Payment"
    payload_model = EMIPayload

    def _split(self, db, p):
        loan = loan_state(db, p.loan_id)
        if loan is None or loan["status"] != "POSTED":
            raise not_found("LOAN_NOT_FOUND", "Loan does not exist or is not active.",
                            {"loan_id": str(p.loan_id)})
        if loan["customer_account_id"] != p.account_id:
            raise business_rule("ACCOUNT_INVALID", "TXN_4002",
                                "This wallet is not the borrower of the loan.")
        if loan["outstanding"] <= 0:
            raise business_rule("LOAN_CLOSED", "TXN_4032",
                                "The loan is fully repaid.")
        if p.prepayment < 0 or p.prepayment.as_tuple().exponent < -4:
            raise business_rule("VALIDATION_ERROR", "TXN_4220",
                                "Prepayment must be >= 0 with at most 4 decimals.")

        pay_date = p.payment_date or today_utc()
        if pay_date > today_utc():
            raise business_rule("VALIDATION_ERROR", "TXN_4220",
                                "Payment date cannot be in the future.")

        k = loan["installments_paid"] + 1
        outstanding = loan["outstanding"]
        interest = quantize(outstanding * loan["annual_rate"] / TWELVE)
        scheduled_principal = loan["emi"] - interest
        if k >= loan["tenor_months"] or scheduled_principal >= outstanding:
            scheduled_principal = outstanding           # final installment
        scheduled_principal = max(scheduled_principal, Decimal("0"))

        remaining_after = outstanding - scheduled_principal
        if p.prepayment > remaining_after:
            raise business_rule(
                "PREPAYMENT_EXCEEDS_OUTSTANDING", "TXN_4033",
                "Prepayment exceeds the outstanding principal.",
                {"maximum_prepayment": str(remaining_after)})

        due = add_months(loan["disbursed_on"], k)
        penalty = (quantize(loan["emi"] * config.LOAN_LATE_PENALTY_RATE)
                   if pay_date > due else Decimal("0"))
        return loan, k, scheduled_principal, interest, penalty, due

    def _catchup_plan(self, db, p):
        loan = loan_state(db, p.loan_id)
        if loan is None or loan["status"] != "POSTED":
            raise not_found("LOAN_NOT_FOUND", "Loan does not exist or is not active.", {"loan_id": str(p.loan_id)})
        if loan["customer_account_id"] != p.account_id:
            raise business_rule("ACCOUNT_INVALID", "TXN_4002", "This wallet is not the borrower of the loan.")
        if loan["outstanding"] <= 0:
            raise business_rule("LOAN_CLOSED", "TXN_4032", "The loan is fully repaid.")
        if p.prepayment < 0 or p.prepayment.as_tuple().exponent < -4:
            raise business_rule("VALIDATION_ERROR", "TXN_4220", "Prepayment must be >= 0 with at most 4 decimals.")
        pay_date = p.payment_date or today_utc()
        if pay_date > today_utc():
            raise business_rule("VALIDATION_ERROR", "TXN_4220", "Payment date cannot be in the future.")
        return plan_catchup(loan, pay_date, p.prepayment)

    def build(self, db, p, actor):
        if p.pay_overdue:
            return self._build_catchup(db, p, actor)
        loan, k, principal, interest, penalty, due = self._split(db, p)
        wallet = load_wallet(db, p.account_id)
        require_owner(actor, wallet)
        require_active(wallet)

        cur, t = loan["currency"], self.transaction_type
        principal_total = principal + p.prepayment
        total = principal_total + interest + penalty
        meta = {"loan_id": str(p.loan_id), "installment": k,
                "customer_account_id": str(wallet.id)}

        def ln(acct, side, amt, text_, **extra):
            e = line(acct, side, amt, cur, text_, t, **meta, **extra)
            e["reference_id"] = p.loan_id
            return e

        entries = [
            ln(wallet.id, "CREDIT", total, "EMI paid", component="EMI_TOTAL"),
            ln(system_account_id(db, "1001", cur), "DEBIT", total,
               "EMI received by NovaPay", component="EMI_TOTAL"),
            ln(system_account_id(db, "2001", cur), "DEBIT", total,
               "Customer liability reduced", component="EMI_TOTAL"),
            ln(system_account_id(db, "1020", cur), "CREDIT", principal_total,
               "Loan principal repaid", component="PRINCIPAL",
               prepayment=str(p.prepayment)),
        ]
        income = interest + penalty
        if income > 0:
            entries.append(ln(system_account_id(db, "4002", cur), "CREDIT",
                              income, "Loan interest and penalty income",
                              component="INTEREST", interest=str(interest),
                              penalty=str(penalty)))
        return BuiltTransaction(
            entries, f"EMI {k} for loan {p.loan_id}", reference_id=p.loan_id,
            context={"installment": k, "principal": str(principal),
                     "interest": str(interest), "penalty": str(penalty),
                     "prepayment": str(p.prepayment), "due_date": due.isoformat(),
                     "total": str(total)})

    def _build_catchup(self, db, p, actor):
        plan = self._catchup_plan(db, p)
        loan = plan["loan"]
        wallet = load_wallet(db, p.account_id)
        require_owner(actor, wallet)
        require_active(wallet)
        cur, t = loan["currency"], self.transaction_type
        meta = {"loan_id": str(p.loan_id), "customer_account_id": str(wallet.id)}
        total = plan["total"]

        def ln(acct, side, amt, text_, **extra):
            e = line(acct, side, amt, cur, text_, t, **meta, **extra)
            e["reference_id"] = p.loan_id
            return e

        entries = [
            ln(wallet.id, "CREDIT", total, "Overdue EMI catch-up paid", component="EMI_TOTAL",
               installments_in_payment=plan["installments"], first_installment=plan["first_installment"],
               installment=plan["first_installment"] + plan["installments"] - 1,
               outstanding_after=str(plan["outstanding_after"]), remaining_tenure=plan["remaining_tenure"],
               revised_emi=str(plan["revised_emi"]), next_emi_date=plan["next_emi_date"],
               breakdown=plan["breakdown"]),
            ln(system_account_id(db, "1001", cur), "DEBIT", total, "EMI received by NovaPay", component="EMI_TOTAL"),
            ln(system_account_id(db, "2001", cur), "DEBIT", total, "Customer liability reduced", component="EMI_TOTAL"),
        ]
        if plan["penalty"] > 0:      # allocation order: (a) penalty interest, (b) regular interest, (c) principal
            entries.append(ln(system_account_id(db, "4002", cur), "CREDIT", plan["penalty"], "Loan penalty interest income",
                              component="PENALTY", penalty=str(plan["penalty"]), penalty_rate=str(config.LOAN_PENALTY_ANNUAL_RATE)))
        if plan["interest"] > 0:
            entries.append(ln(system_account_id(db, "4002", cur), "CREDIT", plan["interest"], "Loan regular interest income",
                              component="INTEREST", interest=str(plan["interest"])))
        if plan["scheduled_principal"] > 0:
            entries.append(ln(system_account_id(db, "1020", cur), "CREDIT", plan["scheduled_principal"], "Loan principal repaid",
                              component="PRINCIPAL", principal_kind="SCHEDULED"))
        if p.prepayment > 0:
            entries.append(ln(system_account_id(db, "1020", cur), "CREDIT", p.prepayment, "Loan partial prepayment",
                              component="PRINCIPAL", principal_kind="PREPAYMENT", prepayment=str(p.prepayment)))
        return BuiltTransaction(
            entries, f"Overdue catch-up of {plan['installments']} EMI(s) for loan {p.loan_id}", reference_id=p.loan_id,
            context={"installment": plan["first_installment"], "catchup": True,
                     "installments": plan["installments"], "total": str(total)})

    def check_limits(self, db, p, built):
        if p.pay_overdue:
            plan = self._catchup_plan(db, p)
            if plan["first_installment"] != built.context["installment"] or str(plan["total"]) != built.context["total"]:
                raise retryable_conflict("Loan state changed during processing; retry.")
            return
        # Wallet is locked: recompute and make sure nobody paid in between.
        _, k, *_ = self._split(db, p)
        if k != built.context["installment"]:
            raise retryable_conflict("Loan state changed during processing; retry.")


register(LoanDisbursementHandler())
register(LoanEMIHandler())
