"""Reversal Summary report (spec A6.3): "All reversals in a period with reasons, showing gross vs. net transaction volumes."

Definitions (per currency, POSTED journals only; amounts are Decimal):
  gross volume     = total DEBIT value of all non-reversal journals posted in the period (what customers did)
  reversed volume  = total DEBIT value of the ORIGINAL journals reversed in the period (by reversal time)
  net volume       = gross - reversed
Reversal journals themselves are never counted as volume. Reasons come from the `reversals` table (migration 029).
"""

from decimal import Decimal

from sqlalchemy import text


def _f4(v):
    return format(Decimal(v), ".4f")


def reversal_summary(db, start=None, end=None, limit=1000):
    params = {"s": start, "e": end, "n": limit}
    rows = db.execute(text("""
        SELECT r.reversal_id, r.original_transaction_id, r.reversal_journal_id, r.reason, r.reversed_by, r.created_at,
               o.transaction_type AS original_type,
               COALESCE((SELECT jsonb_object_agg(cur, amt) FROM (
                    SELECT trim(l.currency) AS cur, SUM(l.amount) AS amt FROM ledger_entries l
                    WHERE l.journal_id = r.original_transaction_id AND l.entry_type = 'DEBIT' GROUP BY trim(l.currency)) x),
                    '{}'::jsonb) AS original_value
        FROM reversals r JOIN journal_transactions o ON o.journal_id = r.original_transaction_id
        WHERE (CAST(:s AS timestamptz) IS NULL OR r.created_at >= :s) AND (CAST(:e AS timestamptz) IS NULL OR r.created_at <= :e)
        ORDER BY r.created_at DESC LIMIT :n"""), params).mappings().all()

    reversed_by_cur, items = {}, []
    for r in rows:
        value = {k: Decimal(str(v)) for k, v in (r["original_value"] or {}).items()}
        for cur, amt in value.items():
            reversed_by_cur[cur] = reversed_by_cur.get(cur, Decimal(0)) + amt
        items.append({"reversal_id": str(r["reversal_id"]), "original_transaction_id": str(r["original_transaction_id"]),
                      "reversal_journal_id": str(r["reversal_journal_id"]), "original_type": r["original_type"],
                      "reason": r["reason"], "reversed_by": r["reversed_by"], "reversed_at": r["created_at"].isoformat(),
                      "original_value": {k: _f4(v) for k, v in value.items()}})

    gross_rows = db.execute(text("""
        SELECT trim(l.currency) AS cur, SUM(l.amount) AS amt, COUNT(DISTINCT j.journal_id) AS n
        FROM ledger_entries l JOIN journal_transactions j ON j.journal_id = l.journal_id
        WHERE j.status = 'POSTED' AND j.transaction_type <> 'REVERSAL' AND l.entry_type = 'DEBIT'
          AND (CAST(:s AS timestamptz) IS NULL OR j.posted_at >= :s) AND (CAST(:e AS timestamptz) IS NULL OR j.posted_at <= :e)
        GROUP BY trim(l.currency) ORDER BY 1"""), params).all()
    gross = {r[0]: (Decimal(r[1]), r[2]) for r in gross_rows}

    volumes = []
    for cur in sorted(set(gross) | set(reversed_by_cur)):
        g, n = gross.get(cur, (Decimal(0), 0))
        rv = reversed_by_cur.get(cur, Decimal(0))
        volumes.append({"currency": cur, "gross_volume": _f4(g), "gross_transactions": n,
                        "reversed_volume": _f4(rv), "net_volume": _f4(g - rv),
                        "reversal_rate_pct": (format((rv / g * 100).quantize(Decimal("0.01")), "f") if g else "0.00")})
    return {"period": {"start": start.isoformat() if start else None, "end": end.isoformat() if end else None},
            "reversal_count": len(items), "volumes": volumes, "reversals": items,
            "note": "Net volume = gross volume of the period minus the original value of transactions reversed in the period."}
