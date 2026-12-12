"""Types 15 (FX conversion) and 23 (nightly FX revaluation, supporting).

FX conversion of `a` source-currency units into target currency T at the
snapshot rate, with markup M (spec example: USD 100 @ 83.42, 0.5% markup):

  source leg (S) - balances in S on its own:
    Cr source wallet a / Dr 2001-S a / Dr SYS-1001-S a / Cr 1050-S a
  target leg (T) - balances in T on its own; G = gross, M = markup, N = G - M:
    Dr target wallet N / Cr SYS-1001-T N / Cr 2001-T N / Dr 1050-T G / Cr 4003-T M

FX Holding (1050) is the per-currency position account. At the conversion rate
the INR value of the positions nets to zero; revaluation marks the drift to
account 4020 (ADR-007). The spec's printed 5-line example does not balance per
currency and omits the customer liability; see docs/submission-notes.md #6.
"""

from datetime import date
from decimal import Decimal
from uuid import UUID

from pydantic import Field
from sqlalchemy import text

from app import config
from app.errors import ApiError, business_rule, retryable_conflict
from app.services import fx_service
from app.services.transactions.base import (
    Amount, BasePayload, BuiltTransaction, TransactionHandler, register,
)
from app.services.transactions.common import (
    ledger_count, line, load_wallet, quantize, require_active,
    require_owner, require_privileged, system_account_id, today_utc,
)


class FXPayload(BasePayload):
    source_account_id: int
    target_account_id: int
    amount: Amount
    purpose_code: str = Field(pattern=r"^[A-Z0-9]{3,20}$")
    rate_snapshot_id: UUID | None = None


class FXConversionHandler(TransactionHandler):
    transaction_type = "FX_CONVERSION"
    type_number = 15
    title = "FX Conversion"
    payload_model = FXPayload

    def build(self, db, p, actor):
        src = load_wallet(db, p.source_account_id, "Source account")
        tgt = load_wallet(db, p.target_account_id, "Target account")
        require_owner(actor, src)
        require_active(src, "Source account", allow_closing=True)     # closure converts foreign balances (scenario 4)
        require_active(tgt, "Target account", allow_closing=True)

        s, t = src.currency.strip(), tgt.currency.strip()
        if s == t:
            raise business_rule("VALIDATION_ERROR", "TXN_4220",
                                "Source and target currencies must differ.")
        if config.BASE_CURRENCY not in (s, t):
            raise business_rule(
                "UNSUPPORTED_PAIR", "TXN_4062",
                f"{s}/{t} is not quoted; convert via {config.BASE_CURRENCY}.")

        res = fx_service.resolve_rate_ex(db, s, t, p.rate_snapshot_id, allow_fallback=True)
        snap, rate, direction = res["snapshot"], res["rate"], res["direction"]
        markup_rate = config.FX_MARKUP_RATE + res["extra_spread"]      # wider spread while on a cached rate
        fb = ({"rate_fallback": "true", "rate_warning": res["warning"]} if res["fallback"] else {})

        gross = quantize(p.amount * rate)
        markup = quantize(gross * markup_rate)
        net = gross - markup
        if net <= 0:
            raise business_rule("VALIDATION_ERROR", "TXN_4220",
                                "Amount is too small to convert.")

        inr_equiv = p.amount if s == config.BASE_CURRENCY else gross
        if inr_equiv > config.FX_MAX_CONVERSION_INR_EQUIV:
            raise business_rule(
                "LIMIT_EXCEEDED", "TXN_4003",
                "Conversion exceeds the per-transaction regulatory limit.",
                {"limit_inr": str(config.FX_MAX_CONVERSION_INR_EQUIV),
                 "inr_equivalent": str(inr_equiv)})

        ty = self.transaction_type
        m = {"rate_snapshot_id": str(snap["snapshot_id"]),
             "applied_rate": str(rate), "direction": direction,
             "purpose_code": p.purpose_code, **fb}
        a = p.amount
        entries = [
            line(src.id, "CREDIT", a, s, "FX: source amount debited", ty, component="FX_SOURCE", **m),
            line(system_account_id(db, "2001", s), "DEBIT", a, s, "FX: customer liability reduced", ty, component="FX_SOURCE"),
            line(system_account_id(db, "1001", s), "DEBIT", a, s, "FX: source funds to NovaPay", ty, component="FX_SOURCE"),
            line(system_account_id(db, "1050", s), "CREDIT", a, s, "FX holding (source currency)", ty, component="FX_SOURCE", **m),
            line(tgt.id, "DEBIT", net, t, "FX: converted amount credited", ty, component="FX_TARGET", **m),
            line(system_account_id(db, "1001", t), "CREDIT", net, t, "FX: target funds from NovaPay", ty, component="FX_TARGET"),
            line(system_account_id(db, "2001", t), "CREDIT", net, t, "FX: customer liability increased", ty, component="FX_TARGET"),
            line(system_account_id(db, "1050", t), "DEBIT", gross, t, "FX holding (target currency)", ty, component="FX_TARGET", **m),
        ]
        if markup > 0:
            entries.append(line(system_account_id(db, "4003", t), "CREDIT",
                                markup, t, "FX conversion revenue", ty,
                                component="FX_MARKUP", markup_rate=str(markup_rate)))

        return BuiltTransaction(
            entries, f"FX {a} {s} to {net} {t} at {rate}",
            context={"snapshot_id": snap["snapshot_id"], "rate": rate,
                     "gross": gross, "markup": markup, "net": net,
                     "source_currency": s, "target_currency": t, "markup_rate": markup_rate})

    def finalize(self, db, p, built, journal_id):
        c = built.context
        db.execute(text("""
            INSERT INTO fx_conversions
              (journal_id, snapshot_id, source_account_id, target_account_id,
               source_currency, target_currency, source_amount,
               gross_target_amount, markup_amount, net_target_amount,
               applied_rate, markup_rate, purpose_code, created_by)
            VALUES (:j, :snap, :sa, :ta, :sc, :tc, :amt, :g, :m, :n, :r, :mr,
                    :pc, (SELECT created_by FROM journal_transactions
                          WHERE journal_id = :j))
        """), {"j": journal_id, "snap": c["snapshot_id"],
               "sa": p.source_account_id, "ta": p.target_account_id,
               "sc": c["source_currency"], "tc": c["target_currency"],
               "amt": p.amount, "g": c["gross"], "m": c["markup"],
               "n": c["net"], "r": c["rate"], "mr": c["markup_rate"],
               "pc": p.purpose_code})


class RevaluationPayload(BasePayload):
    as_of_date: date


class FXRevaluationHandler(TransactionHandler):
    """Nightly unrealised FX gain/loss (spec A3.3, ADR-007)."""

    transaction_type = "FX_REVALUATION"
    type_number = 23
    title = "FX Revaluation (supporting)"
    payload_model = RevaluationPayload

    def _plan(self, db, p):
        if p.as_of_date > today_utc():
            raise business_rule("VALIDATION_ERROR", "TXN_4220",
                                "Revaluation date cannot be in the future.")
        plan = fx_service.unrealised_plan(db)
        adj = quantize(plan["adjustment"])
        if adj == 0:
            raise business_rule("NOTHING_TO_REVALUE", "TXN_4063",
                                "Unrealised FX result is already up to date.",
                                {"booked": str(plan["booked"])})
        return plan, adj

    def build(self, db, p, actor):
        require_privileged(actor, "FX revaluation")
        plan, adj = self._plan(db, p)
        cur, t = config.BASE_CURRENCY, self.transaction_type
        meta = {"as_of_date": p.as_of_date.isoformat(),
                "positions": plan["positions"],
                "target_unrealised": str(plan["target"]),
                "previously_booked": str(plan["booked"])}
        pos, pnl = system_account_id(db, "1050", cur), system_account_id(db, "4020", cur)
        if adj > 0:
            entries = [line(pos, "DEBIT", adj, cur, "Unrealised FX gain: position revalued", t, **meta),
                       line(pnl, "CREDIT", adj, cur, "Unrealised FX gain", t, **meta)]
        else:
            entries = [line(pnl, "DEBIT", -adj, cur, "Unrealised FX loss", t, **meta),
                       line(pos, "CREDIT", -adj, cur, "Unrealised FX loss: position revalued", t, **meta)]
        locks = [system_account_id(db, "1050", c) for c in fx_service.foreign_currencies(db)]
        return BuiltTransaction(
            entries, f"FX revaluation as of {p.as_of_date}",
            extra_lock_ids=locks, context={"adjustment": str(adj)})

    def check_limits(self, db, p, built):
        if ledger_count(db, tx_types=[self.transaction_type],
                        meta={"as_of_date": p.as_of_date.isoformat()},
                        exclude_reversed=True):
            raise business_rule("ALREADY_REVALUED", "TXN_4064",
                                f"Revaluation for {p.as_of_date} already ran.")
        _, adj = self._plan(db, p)
        if str(adj) != built.context["adjustment"]:
            raise retryable_conflict("FX positions changed during revaluation; retry.")


register(FXConversionHandler())
register(FXRevaluationHandler())


# ----------------------------------------------------------------- type 26: realised FX gain/loss (follow-on journal)

class RealisedPayload(BasePayload):
    conversion_journal_id: UUID


class FXRealisedHandler(TransactionHandler):
    """Supporting type 26: realised gain/loss when a foreign position is reduced (spec A3.3). See services/fx_realised.py."""

    transaction_type = "FX_REALISED_PL"
    type_number = 26
    title = "FX Realised Gain/Loss (supporting)"
    payload_model = RealisedPayload

    def build(self, db, p, actor):
        from app.services import fx_realised
        require_privileged(actor, "Realised FX result")
        res = fx_realised.plan(db, p.conversion_journal_id)
        if res is None:
            raise business_rule("NOTHING_TO_REALISE", "TXN_4065", "The conversion has no realised gain or loss.")
        amount = quantize(res["result"])
        cur, t = config.BASE_CURRENCY, self.transaction_type
        meta = {"conversion_journal_id": str(p.conversion_journal_id), "foreign_currency": res["currency"],
                "units_out": str(res["units_out"]), "average_cost_inr": str(quantize(res["avg_cost"])),
                "cost_removed_inr": str(res["cost_removed"]), "proceeds_inr": str(res["proceeds"])}
        pos = system_account_id(db, "1050", cur)
        if amount > 0:       # paid out more INR than the INR taken in for these units: a realised LOSS
            entries = [line(system_account_id(db, "5010", cur), "DEBIT", amount, cur, "Realised FX loss", t, **meta),
                       line(pos, "CREDIT", amount, cur, "FX holding adjusted to cost (realised loss)", t, **meta)]
        else:
            amount = -amount
            entries = [line(pos, "DEBIT", amount, cur, "FX holding adjusted to cost (realised gain)", t, **meta),
                       line(system_account_id(db, "4003", cur), "CREDIT", amount, cur, "Realised FX gain", t, **meta)]
        b = BuiltTransaction(entries, f"Realised FX {'loss' if entries[0]['narrative'] == 'Realised FX loss' else 'gain'} on {p.conversion_journal_id}",
                             reference_id=p.conversion_journal_id, context={"amount": str(amount)})
        for e in entries:
            e["reference_id"] = p.conversion_journal_id
        return b

    def check_limits(self, db, p, built):
        if ledger_count(db, tx_types=[self.transaction_type], exclude_reversed=True,
                        meta={"conversion_journal_id": str(p.conversion_journal_id)}):
            raise business_rule("ALREADY_REALISED", "TXN_4066", "The realised result of this conversion is already booked.")


register(FXRealisedHandler())
