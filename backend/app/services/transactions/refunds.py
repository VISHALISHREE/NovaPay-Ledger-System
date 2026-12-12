"""Types 16 (full refund) and 17 (partial refund), plus the REVERSAL handler.

Refunds are NEW corrective journals referencing the original (no-mutation
principle, spec A5); they are never booked as fresh credits (Incident Card 8).

Principal returned r:
  third-party payment:  Dr wallet r / Cr 2001 r / Dr 2002 r / Cr 1010 r
  P2P transfer:         Dr payer r / Cr payee r
Customer-paid fee F and tax T come back per policy (spec A5.2):
  PROPORTIONAL  F * r / A      FULL  all of F (once)      NONE  nothing
  Dr wallet / Cr SYS-1001 / Cr 2001 / Dr 4001 (or 2020).
"""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import Field
from sqlalchemy import text

from app import config
from app.errors import business_rule, not_found
from app.services import refund_breaker
from app.services.transactions.base import (
    Amount, BasePayload, BuiltTransaction, Currency, TransactionHandler,
    register,
)
from app.services.transactions.common import (
    THIRD_PARTY_TYPES, is_reversed, line, original_payment,
    quantize, require_privileged, returned_component, returned_principal,
    system_account_id, uncharge_lines,
)

Policy = Literal["PROPORTIONAL", "FULL", "NONE"]


class RefundPayload(BasePayload):
    original_journal_id: UUID
    currency: Currency
    reason: str = Field(min_length=1, max_length=200)
    fee_policy: Policy | None = None


class PartialRefundPayload(RefundPayload):
    amount: Amount


def _fee_share(total, already, policy, amount, principal, exhausts):
    """Fee/tax returned by this refund under the policy, capped at what is
    still unreturned."""

    left = total - already
    if left <= 0 or policy == "NONE":
        return Decimal(0)
    if policy == "FULL" or exhausts:
        return left
    return min(quantize(total * amount / principal), left)


class _RefundBase(TransactionHandler):
    default_policy_full = False

    def _plan(self, db, p, amount):
        orig = original_payment(db, p.original_journal_id)
        if orig is None:
            raise not_found("TRANSACTION_NOT_FOUND",
                            "Original transaction not found.")
        supported = THIRD_PARTY_TYPES + ("P2P_TRANSFER",)
        if orig["type"] not in supported or orig["payer"] is None:
            raise business_rule("INVALID_ORIGINAL", "TXN_4044",
                                "This transaction type cannot be refunded.")
        if orig["status"] != "POSTED":
            raise business_rule("INVALID_ORIGINAL", "TXN_4044",
                                "Original transaction is not POSTED.")
        if p.currency != orig["currency"]:
            raise business_rule("ACCOUNT_INVALID", "TXN_4002",
                                "Currency differs from the original.")
        if is_reversed(db, p.original_journal_id):
            raise business_rule("ALREADY_REVERSED", "TXN_4042",
                                "A reversed transaction cannot be refunded.")
        age = datetime.now(timezone.utc) - orig["posted_at"]
        if age > timedelta(days=config.REFUND_WINDOW_DAYS):
            raise business_rule(
                "REFUND_WINDOW_EXPIRED", "TXN_4045",
                f"Refunds are allowed within {config.REFUND_WINDOW_DAYS} days.")
        if orig["type"] == "P2P_TRANSFER" and orig["payee"] is None:
            raise business_rule("INVALID_ORIGINAL", "TXN_4044",
                                "P2P transfer has no recipient.")
        return orig

    def _entries(self, db, p, orig, amount, policy):
        original_id, cur, t = p.original_journal_id, orig["currency"], self.transaction_type
        payer = orig["payer"]
        already = returned_principal(db, original_id, payer)
        exhausts = already + amount == orig["principal"]

        def ln(acct, side, text_):
            e = line(acct, side, amount, cur, f"Refund: {text_}", t,
                     component="PRINCIPAL", original_journal_id=str(original_id),
                     reason=p.reason)
            e["reference_id"] = original_id
            return e

        if orig["type"] == "P2P_TRANSFER":
            entries = [ln(payer, "DEBIT", "returned to sender"),
                       ln(orig["payee"], "CREDIT", "returned by recipient")]
        else:
            entries = [
                ln(payer, "DEBIT", "returned to customer"),
                ln(system_account_id(db, "2001", cur), "CREDIT",
                   "customer liability increased"),
                ln(system_account_id(db, "2002", cur), "DEBIT",
                   "payable to third party reduced"),
                ln(system_account_id(db, "1010", cur), "CREDIT",
                   "settlement pending reduced"),
            ]

        returned = {}
        for comp, total, code in (("FEE", orig["fee"], "4001"),
                                  ("TAX", orig["tax"], "2020")):
            share = _fee_share(
                total, returned_component(db, original_id, payer, comp),
                policy, amount, orig["principal"], exhausts)
            returned[comp.lower()] = str(share)
            if share > 0:
                entries += uncharge_lines(db, payer, share, cur, t, "Refund",
                                          code, comp, original_id)
        return entries, returned, already

    def check_limits(self, db, p, built):
        # Accounts are locked: re-read the returned total race-free, re-check
        # the cap, and recompute the fee split if a concurrent refund landed
        # between build() and the lock (so legitimate refunds still succeed).
        orig = original_payment(db, p.original_journal_id)
        if is_reversed(db, p.original_journal_id):
            raise business_rule("ALREADY_REVERSED", "TXN_4042",
                                "A reversed transaction cannot be refunded.")
        already = returned_principal(db, p.original_journal_id, orig["payer"])
        amount = built.context["amount"]

        if self.transaction_type == "REFUND_FULL" and already > 0:
            raise business_rule("ALREADY_REFUNDED", "TXN_4047",
                                "The transaction was already (partly) refunded.",
                                {"already_returned": str(already)})
        remaining = orig["principal"] - already
        if amount > remaining:
            raise business_rule(
                "REFUND_EXCEEDS_ORIGINAL", "TXN_4046",
                "Refund exceeds the remaining refundable amount.",
                {"remaining": str(remaining), "requested": str(amount)})

        # Part C case study 4: halt refunds if the refund/payment ratio is out of proportion (operator reset).
        refund_breaker.guard(db, orig["currency"], amount, orig["type"] in THIRD_PARTY_TYPES)

        if str(already) != built.context["already_returned"]:
            entries, returned, already = self._entries(
                db, p, orig, amount, built.context["fee_policy"])
            built.entries = entries
            built.context.update(returned)
            built.context["already_returned"] = str(already)


class FullRefundHandler(_RefundBase):
    transaction_type = "REFUND_FULL"
    type_number = 16
    title = "Refund (Full)"
    payload_model = RefundPayload

    def build(self, db, p, actor):
        require_privileged(actor, "Refund")
        orig = self._plan(db, p, None)
        already = returned_principal(db, p.original_journal_id, orig["payer"])
        if already > 0:
            raise business_rule(
                "ALREADY_REFUNDED", "TXN_4047",
                "The transaction was already (partly) refunded; use a "
                "partial refund for the remainder.",
                {"already_returned": str(already)})
        policy = p.fee_policy or "FULL"
        amount = orig["principal"]
        entries, returned, already = self._entries(db, p, orig, amount, policy)
        return BuiltTransaction(
            entries, f"Full refund of {p.original_journal_id}: {p.reason}",
            reference_id=p.original_journal_id,
            context={"amount": amount, "already_returned": str(already),
                     "fee_policy": policy, **returned})


class PartialRefundHandler(_RefundBase):
    transaction_type = "REFUND_PARTIAL"
    type_number = 17
    title = "Refund (Partial)"
    payload_model = PartialRefundPayload

    def build(self, db, p, actor):
        require_privileged(actor, "Refund")
        orig = self._plan(db, p, p.amount)
        already = returned_principal(db, p.original_journal_id, orig["payer"])
        remaining = orig["principal"] - already
        if p.amount > remaining:
            raise business_rule(
                "REFUND_EXCEEDS_ORIGINAL", "TXN_4046",
                "Refund exceeds the remaining refundable amount.",
                {"remaining": str(remaining), "requested": str(p.amount)})
        policy = p.fee_policy or config.REFUND_FEE_POLICY
        entries, returned, already = self._entries(db, p, orig, p.amount, policy)
        return BuiltTransaction(
            entries, f"Partial refund of {p.original_journal_id}: {p.reason}",
            reference_id=p.original_journal_id,
            context={"amount": p.amount, "already_returned": str(already),
                     "fee_policy": policy, **returned})


# ----------------------------------------------------------------- REVERSAL

class ReversalPayload(BasePayload):
    original_journal_id: UUID
    reason: str = Field(min_length=1, max_length=200)


class ReversalHandler(TransactionHandler):
    """Full reversal: an exact mirror journal referencing the original
    (spec A5.1). Supporting type (not one of the 20)."""

    transaction_type = "REVERSAL"
    type_number = 22
    title = "Full Reversal (supporting)"
    payload_model = ReversalPayload

    def build(self, db, p, actor):
        require_privileged(actor, "Reversal")
        head = db.execute(text(
            "SELECT transaction_type, status FROM journal_transactions "
            "WHERE journal_id = :id"), {"id": p.original_journal_id}).first()
        if head is None:
            raise not_found("TRANSACTION_NOT_FOUND",
                            "Original transaction not found.")
        if head[1] != "POSTED":
            raise business_rule("INVALID_ORIGINAL", "TXN_4044",
                                "Only POSTED transactions can be reversed.")
        if head[0] == "REVERSAL":
            raise business_rule("INVALID_ORIGINAL", "TXN_4044",
                                "A reversal cannot be reversed.")

        rows = db.execute(text("""
            SELECT account_id, entry_type, amount, currency
            FROM ledger_entries WHERE journal_id = :id ORDER BY chain_position
        """), {"id": p.original_journal_id}).all()

        entries = []
        for account_id, side, amount, cur in rows:
            e = line(account_id, "CREDIT" if side == "DEBIT" else "DEBIT",
                     amount, cur.strip(), f"Reversal of journal {p.original_journal_id}",
                     "REVERSAL", original_journal_id=str(p.original_journal_id),
                     reversal_reason=p.reason)
            e["reference_id"] = p.original_journal_id
            entries.append(e)
        return BuiltTransaction(
            entries, f"Reversal of {head[0]}: {p.reason}",
            reference_id=p.original_journal_id,
            context={"original_type": head[0]})

    def check_limits(self, db, p, built):
        if is_reversed(db, p.original_journal_id):
            raise business_rule("ALREADY_REVERSED", "TXN_4042",
                                "This transaction has already been reversed.")
        payment = original_payment(db, p.original_journal_id)
        if payment and payment["payer"] is not None and returned_principal(
                db, p.original_journal_id, payment["payer"]) > 0:
            raise business_rule(
                "ALREADY_PARTIALLY_RETURNED", "TXN_4048",
                "The transaction has refunds/chargebacks; a full reversal "
                "would return the money twice.")

    def finalize(self, db, p, built, journal_id):
        """Reversing a points journal must also reverse the points ledger; record the reversal (A5.3) and the original
        transaction's POSTED -> REVERSAL_PENDING -> REVERSED lifecycle (A4.1) in the same transaction."""
        record_reversal(db, p.original_journal_id, journal_id, p.reason)
        db.execute(text("""
            INSERT INTO reward_points_ledger (account_id, points, reason, journal_id)
            SELECT account_id, -points, 'REVERSAL', :new
            FROM reward_points_ledger WHERE journal_id = :orig
        """), {"new": journal_id, "orig": p.original_journal_id})


def record_reversal(db, original_journal_id, reversal_journal_id, reason):
    """Insert the reversals row and the original's lifecycle events. Runs inside the posting transaction."""
    info = db.execute(text("""
        SELECT r.idempotency_key, r.created_by, o.transaction_type
        FROM journal_transactions r, journal_transactions o
        WHERE r.journal_id = :r AND o.journal_id = :o"""), {"r": reversal_journal_id, "o": original_journal_id}).first()
    db.execute(text("""
        INSERT INTO reversals (original_transaction_id, reversal_journal_id, reversal_idempotency_key, reason, reversed_by)
        VALUES (:o, :r, :k, :why, :by)"""), {"o": original_journal_id, "r": reversal_journal_id, "k": info[0],
                                             "why": reason or "Transaction reversal", "by": info[1]})
    t = db.execute(text("SELECT clock_timestamp()")).scalar_one()
    # distinct, increasing timestamps: events are ordered by (occurred_at, event_id) and a shared timestamp left the order to the random v7 id
    for step, (frm, to) in enumerate((("POSTED", "REVERSAL_PENDING"), ("REVERSAL_PENDING", "REVERSED"))):
        db.execute(text("""
            INSERT INTO transaction_lifecycle_events (journal_id, user_id, idempotency_key, transaction_type, from_state,
                                                      to_state, detail, occurred_at)
            VALUES (:j, :u, :k, :t, :f, :s, :d, :at)"""),
                   {"j": original_journal_id, "u": info[1], "k": info[0], "t": info[2], "f": frm, "s": to,
                    "d": f"reversal journal {reversal_journal_id}: {reason}"[:500],
                    "at": t + timedelta(microseconds=step)})


for _h in (FullRefundHandler(), PartialRefundHandler(), ReversalHandler()):
    register(_h)
