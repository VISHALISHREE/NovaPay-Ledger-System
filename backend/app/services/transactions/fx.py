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
from app.errors import ApiError, business_rule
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
        require_active(src, "Source account")
        require_active(tgt, "Target account")

        s, t = src.currency.strip(), tgt.currency.strip()
        if s == t:
            raise business_rule("VALIDATION_ERROR", "TXN_4220",
                                "Source and target currencies must differ.")
        if config.BASE_CURRENCY not in (s, t):
            raise business_rule(
                "UNSUPPORTED_PAIR", "TXN_4062",
                f"{s}/{t} is not quoted; convert via {config.BASE_CURRENCY}.")

        snap, rate, direction = fx_service.resolve_rate(
            db, s, t, p.rate_snapshot_id)

        gross = quantize(p.amount * rate)
        markup = quantize(gross * config.FX_MARKUP_RATE)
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
             "purpose_code": p.purpose_code}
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
                                component="FX_MARKUP", markup_rate=str(config.FX_MARKUP_RATE)))

        return BuiltTransaction(
            entries, f"FX {a} {s} to {net} {t} at {rate}",
            context={"snapshot_id": snap["snapshot_id"], "rate": rate,
                     "gross": gross, "markup": markup, "net": net,
                     "source_currency": s, "target_currency": t})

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
               "n": c["net"], "r": c["rate"], "mr": config.FX_MARKUP_RATE,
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
            raise ApiError(409, "CONFLICT", "TXN_4091",
                           "FX positions changed during revaluation; retry.")


register(FXConversionHandler())
register(FXRevaluationHandler())
