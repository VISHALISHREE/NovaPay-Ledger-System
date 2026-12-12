"""Realised FX gain/loss on conversion (spec A3.3: "Realised P&L: created automatically when a FX conversion transaction is
processed. The difference between the original rate and the conversion rate generates a gain or loss entry.").

Method: weighted-average cost of the foreign position, built from the immutable `fx_conversions` history of each foreign
currency S, in journal order:
  INR -> S (position built):   units += gross S received;   cost_inr += INR given
  S -> INR (position reduced): units_out = S given. avg = cost_inr / units. cost removed = units_out x avg.
                               proceeds booked at the conversion rate = G (gross INR)
                               realised result = G - cost removed     (positive = NovaPay paid out more INR than it took in
                                                                       for those units = LOSS; negative = GAIN)
The conversion journal itself is not changed (its legs are booked at the conversion rate, ADR-007). A SECOND, automatic journal
(`FX_REALISED_PL`, type 26) books the difference to the INR FX holding (1050) against 5010 (loss) or 4003 (gain). It is posted
right after the conversion through the normal pipeline with the key `fx-realised-<conversion journal id>` (exactly once), and
`backfill_missing()` posts any that a crash left out. Conversions that only BUILD a position have no realised result.
Limitation: unrealised revaluation (4020) already booked is not reversed here; the next revaluation re-targets the position
(`unrealised_plan` uses the carrying value after realised entries), so the same movement is not counted twice.
"""

import logging
from decimal import Decimal

from sqlalchemy import text

from app import config

logger = logging.getLogger("novapay.fx_realised")
Q4 = Decimal("0.0001")


def history(db, currency, up_to_journal_id=None):
    """Conversions touching `currency` in posting order, as plain dicts (reversed conversions excluded)."""
    rows = db.execute(text("""
        SELECT c.journal_id, trim(c.source_currency) AS src, trim(c.target_currency) AS tgt, c.source_amount, c.gross_target_amount,
               j.posted_at
        FROM fx_conversions c JOIN journal_transactions j ON j.journal_id = c.journal_id
        WHERE j.status = 'POSTED' AND (trim(c.source_currency) = :c OR trim(c.target_currency) = :c)
          AND NOT EXISTS (SELECT 1 FROM journal_transactions r WHERE r.transaction_type = 'REVERSAL' AND r.status = 'POSTED'
                          AND r.reference_id = c.journal_id)
        ORDER BY (SELECT min(l.chain_position) FROM ledger_entries l WHERE l.journal_id = c.journal_id)"""), {"c": currency}).mappings().all()
    out = []
    for r in rows:
        out.append(dict(r))
        if up_to_journal_id is not None and str(r["journal_id"]) == str(up_to_journal_id):
            break
    return out


def realised_for(hist, journal_id, currency, base=config.BASE_CURRENCY):
    """Pure function: replay `hist` (list of conversion dicts) and return the realised result of the conversion `journal_id`
    when it REDUCES the `currency` position (currency -> base), else None.
    -> {"units_out", "avg_cost", "cost_removed", "proceeds", "result"} with result > 0 = loss, < 0 = gain."""
    units, cost = Decimal(0), Decimal(0)
    for h in hist:
        if h["tgt"] == currency and h["src"] == base:                    # INR -> S: position built
            units += Decimal(h["gross_target_amount"])
            cost += Decimal(h["source_amount"])
        elif h["src"] == currency and h["tgt"] == base:                  # S -> INR: position reduced
            out = Decimal(h["source_amount"])
            avg = (cost / units) if units > 0 else Decimal(0)
            removed_units = min(out, units) if units > 0 else Decimal(0)
            removed = (removed_units * avg)
            if str(h["journal_id"]) == str(journal_id):
                proceeds = Decimal(h["gross_target_amount"])
                return {"units_out": out, "avg_cost": avg, "cost_removed": removed.quantize(Q4), "proceeds": proceeds,
                        "result": (proceeds - removed.quantize(Q4)) if removed_units > 0 else Decimal(0)}
            units -= removed_units
            cost -= removed
    return None


def plan(db, conversion_journal_id):
    """Realised result of one conversion, or None if it builds a position / nothing to book."""
    row = db.execute(text("SELECT trim(source_currency), trim(target_currency) FROM fx_conversions WHERE journal_id = :j"),
                     {"j": conversion_journal_id}).first()
    if row is None:
        return None
    src, tgt = row
    if tgt != config.BASE_CURRENCY or src == config.BASE_CURRENCY:
        return None
    res = realised_for(history(db, src, conversion_journal_id), conversion_journal_id, src)
    if res is None or res["result"].quantize(Q4) == 0:
        return None
    return {"currency": src, **res}


def post_realised_pl(conversion_journal_id, actor="SYSTEM:fx-realised"):
    """Post the follow-on journal (idempotent). Returns the posted body, or None when there is nothing to book."""
    from app.database import SessionLocal
    from app.services.transaction_executor import process_transaction

    db = SessionLocal()
    try:
        if plan(db, conversion_journal_id) is None:
            return None
    finally:
        db.close()
    return process_transaction(actor, f"fx-realised-{conversion_journal_id}", {
        "transaction_type": "FX_REALISED_PL", "payload": {"conversion_journal_id": str(conversion_journal_id)}}).body


def backfill_missing(limit=200):
    """Post realised journals for conversions that have none yet (e.g. the process died right after the conversion)."""
    from app.database import SessionLocal
    db = SessionLocal()
    try:
        ids = [r[0] for r in db.execute(text("""
            SELECT c.journal_id FROM fx_conversions c JOIN journal_transactions j ON j.journal_id = c.journal_id
            WHERE j.status = 'POSTED' AND trim(c.target_currency) = :b AND trim(c.source_currency) <> :b
              AND NOT EXISTS (SELECT 1 FROM journal_transactions p WHERE p.transaction_type = 'FX_REALISED_PL'
                              AND p.reference_id = c.journal_id AND p.status = 'POSTED')
              AND NOT EXISTS (SELECT 1 FROM journal_transactions r WHERE r.transaction_type = 'REVERSAL' AND r.status = 'POSTED'
                              AND r.reference_id = c.journal_id)
            ORDER BY j.posted_at LIMIT :n"""), {"b": config.BASE_CURRENCY, "n": limit}).all()]
    finally:
        db.close()
    posted = 0
    for jid in ids:
        try:
            if post_realised_pl(jid):
                posted += 1
        except Exception:                          # noqa: BLE001 - one bad conversion must not stop the rest
            logger.exception("realised P&L backfill failed for %s", jid)
    return posted
