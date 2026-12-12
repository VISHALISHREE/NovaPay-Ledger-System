"""External reconciliation report (spec A6.3): "Comparison of ledger balances against external system balances (bank
statements, payment gateway settlements)."

The caller supplies the external statement (reference, amount, currency, direction IN|OUT, optional value date) and an
optional closing balance; the report matches it to the ledger's external-facing movements for the same period:

  BANK_STATEMENT      customer deposits by bank transfer (type 1, reference = bank_reference), withdrawals (type 3) and
                      closure sweeps (type 20) - reference = the journal id (also sent to the bank as its payout reference)
  GATEWAY_SETTLEMENT  card deposits (type 2, reference = gateway_reference)

Outcomes per external line: MATCHED, AMOUNT_MISMATCH, DIRECTION_MISMATCH, CURRENCY_MISMATCH, MISSING_IN_LEDGER,
DUPLICATE_EXTERNAL_REFERENCE; per ledger movement with no external line: MISSING_IN_EXTERNAL. The report is read-only
(it never posts a correction: a difference is a case for a human; corrections are new journals). With record=True
the outcome is stored in `system_checks` (check_name external_reconciliation:<SOURCE>).
"""

from datetime import datetime
from decimal import Decimal, InvalidOperation

from sqlalchemy import text

from app.errors import validation_error

SOURCES = {
    "BANK_STATEMENT": {"types": ("CUSTOMER_DEPOSIT", "CUSTOMER_WITHDRAWAL", "ACCOUNT_CLOSURE_SWEEP"), "ref_keys": ("bank_reference",)},
    "GATEWAY_SETTLEMENT": {"types": ("CUSTOMER_DEPOSIT_CARD",), "ref_keys": ("gateway_reference",)},
}
MAX_ITEMS = 5000


def _f4(v):
    return format(Decimal(v), ".4f")


def _dec(value, field):
    try:
        d = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise validation_error(f"{field} must be a decimal string.")
    if isinstance(value, float) or d <= 0:
        raise validation_error(f"{field} must be a positive decimal string (never a float).")
    return d


def parse_items(raw_items):
    if not isinstance(raw_items, list) or not raw_items:
        raise validation_error("items must be a non-empty list of external statement lines.")
    if len(raw_items) > MAX_ITEMS:
        raise validation_error(f"At most {MAX_ITEMS} lines per reconciliation.")
    items = []
    for i, it in enumerate(raw_items):
        if not isinstance(it, dict):
            raise validation_error(f"items[{i}] must be an object.")
        ref = str(it.get("reference", "")).strip()
        if not ref:
            raise validation_error(f"items[{i}].reference is required.")
        direction = str(it.get("direction", "")).upper()
        if direction not in ("IN", "OUT"):
            raise validation_error(f"items[{i}].direction must be IN or OUT.")
        cur = str(it.get("currency", "INR")).upper()
        if len(cur) != 3:
            raise validation_error(f"items[{i}].currency must be a 3-letter code.")
        items.append({"reference": ref, "amount": _dec(it.get("amount"), f"items[{i}].amount"), "direction": direction,
                      "currency": cur, "value_date": it.get("value_date")})
    return items


def _ledger_movements(db, source, start, end):
    cfg = SOURCES[source]
    rows = db.execute(text("""
        SELECT j.journal_id, j.transaction_type, j.posted_at, trim(l.currency) AS cur, l.amount, l.entry_type, l.metadata
        FROM journal_transactions j
        JOIN ledger_entries l ON l.journal_id = j.journal_id
        JOIN financial_accounts f ON f.id = l.account_id
        JOIN account_catalog c ON c.id = f.catalog_id
        WHERE j.status = 'POSTED' AND j.transaction_type = ANY(:types)
          AND f.owner_reference <> 'NOVAPAY_SYSTEM' AND c.account_code IN ('1001','1002','1003')
          AND NOT EXISTS (SELECT 1 FROM journal_transactions r WHERE r.transaction_type = 'REVERSAL' AND r.status = 'POSTED'
                          AND r.reference_id = j.journal_id)
          AND (CAST(:s AS timestamptz) IS NULL OR j.posted_at >= :s) AND (CAST(:e AS timestamptz) IS NULL OR j.posted_at <= :e)
        ORDER BY j.posted_at"""), {"types": list(cfg["types"]), "s": start, "e": end}).mappings().all()
    moves = []
    for r in rows:
        meta = r["metadata"] or {}
        ref = next((meta[k] for k in cfg["ref_keys"] if meta.get(k)), None) or str(r["journal_id"])
        moves.append({"journal_id": str(r["journal_id"]), "type": r["transaction_type"], "reference": str(ref),
                      "currency": r["cur"], "amount": Decimal(r["amount"]),
                      "direction": "IN" if r["entry_type"] == "DEBIT" else "OUT",        # wallet debit = money received
                      "posted_at": r["posted_at"].isoformat() if r["posted_at"] else None,
                      "alt_reference": str(r["journal_id"])})
    return moves


def reconcile_external(db, source, items, start=None, end=None, closing_balance=None, record=False, actor="SYSTEM"):
    source = str(source or "").upper()
    if source not in SOURCES:
        raise validation_error(f"source must be one of {', '.join(SOURCES)}.")
    items = parse_items(items)
    moves = _ledger_movements(db, source, start, end)
    by_ref = {}
    for m in moves:
        by_ref.setdefault(m["reference"], []).append(m)
        by_ref.setdefault(m["alt_reference"], []).append(m)

    seen, results, matched_journals = {}, [], set()
    for it in items:
        entry = {"reference": it["reference"], "amount": _f4(it["amount"]), "direction": it["direction"],
                 "currency": it["currency"], "value_date": it["value_date"]}
        if it["reference"] in seen:
            entry.update(status="DUPLICATE_EXTERNAL_REFERENCE", detail="the external statement lists this reference twice")
            results.append(entry)
            continue
        seen[it["reference"]] = True
        candidates = [m for m in by_ref.get(it["reference"], []) if m["journal_id"] not in matched_journals]
        if not candidates:
            entry.update(status="MISSING_IN_LEDGER", detail="no ledger movement carries this reference")
            results.append(entry)
            continue
        m = candidates[0]
        matched_journals.add(m["journal_id"])
        entry["journal_id"] = m["journal_id"]
        entry["ledger_amount"] = _f4(m["amount"])
        if m["currency"] != it["currency"]:
            entry.update(status="CURRENCY_MISMATCH", detail=f"ledger currency is {m['currency']}")
        elif m["direction"] != it["direction"]:
            entry.update(status="DIRECTION_MISMATCH", detail=f"ledger direction is {m['direction']}")
        elif m["amount"] != it["amount"]:
            entry.update(status="AMOUNT_MISMATCH", detail=f"difference {_f4(it['amount'] - m['amount'])}")
        else:
            entry.update(status="MATCHED")
        results.append(entry)

    unmatched_ledger = [{"journal_id": m["journal_id"], "type": m["type"], "reference": m["reference"],
                         "amount": _f4(m["amount"]), "currency": m["currency"], "direction": m["direction"],
                         "posted_at": m["posted_at"], "status": "MISSING_IN_EXTERNAL"}
                        for m in moves if m["journal_id"] not in matched_journals]

    totals = {}
    for m in moves:
        t = totals.setdefault(m["currency"], {"ledger_in": Decimal(0), "ledger_out": Decimal(0),
                                               "external_in": Decimal(0), "external_out": Decimal(0)})
        t["ledger_in" if m["direction"] == "IN" else "ledger_out"] += m["amount"]
    for it in items:
        t = totals.setdefault(it["currency"], {"ledger_in": Decimal(0), "ledger_out": Decimal(0),
                                                "external_in": Decimal(0), "external_out": Decimal(0)})
        t["external_in" if it["direction"] == "IN" else "external_out"] += it["amount"]
    by_currency = []
    for cur, t in sorted(totals.items()):
        net_ledger, net_ext = t["ledger_in"] - t["ledger_out"], t["external_in"] - t["external_out"]
        by_currency.append({"currency": cur, **{k: _f4(v) for k, v in t.items()},
                            "net_ledger": _f4(net_ledger), "net_external": _f4(net_ext), "difference": _f4(net_ext - net_ledger)})

    counts = {}
    for r in results + unmatched_ledger:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    discrepancies = sum(v for k, v in counts.items() if k != "MATCHED")
    status = "RECONCILED" if discrepancies == 0 else "DISCREPANCIES"
    report = {"source": source, "status": status,
              "period": {"start": start.isoformat() if start else None, "end": end.isoformat() if end else None},
              "external_lines": len(items), "ledger_movements": len(moves), "counts": counts,
              "discrepancy_count": discrepancies, "totals_by_currency": by_currency, "lines": results,
              "ledger_only": unmatched_ledger,
              "closing_balance": None}
    if closing_balance is not None:
        try:
            cb = Decimal(str(closing_balance))
        except InvalidOperation:
            raise validation_error("closing_balance must be a decimal string.")
        report["closing_balance"] = {"external": _f4(cb)}
    if record:
        db.execute(text("""
            INSERT INTO system_checks (check_name, status, detail, checked_at) VALUES (:n, :s, :d, now())
            ON CONFLICT (check_name) DO UPDATE SET status = EXCLUDED.status, detail = EXCLUDED.detail, checked_at = now()"""),
                   {"n": f"external_reconciliation:{source}", "s": "OK" if status == "RECONCILED" else "MISMATCH",
                    "d": f"{status}: {discrepancies} discrepancies, {len(items)} external lines, {len(moves)} ledger movements; by {actor}"})
        db.commit()
    return report
