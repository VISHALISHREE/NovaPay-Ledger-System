"""FX holding discrepancy detection and rounding-residue measurement (Part C, case study 2, questions 3 and 4).

Revolut's loss came from floating-point error summing up in the FX holding account unseen. Here all arithmetic is
`Decimal`/`NUMERIC`, so two independent checks are run automatically and raise operations alerts:

1. LIABILITY DRIFT (exact, threshold 0). ADR-006 invariant: per currency, the customer-liability account 2001 equals the
   sum of customer wallets. Any non-zero difference is a defect, never "noise", and raises a CRITICAL alert.
2. ROUNDING RESIDUE (measured, threshold configurable). Every conversion stores the exact inputs (source amount, applied
   rate, markup rate) next to the amounts it booked. Exact value = source_amount * applied_rate (up to 12 decimals); the
   booked gross is that value rounded to 4 decimals. The residue per conversion is booked - exact and must never exceed
   half a unit of the 4th decimal (0.00005); a larger value means the arithmetic layer is wrong (CRITICAL). The residues are
   summed per day and target currency, and a WARNING is raised when the absolute daily sum reaches
   FX_ROUNDING_ALERT_THRESHOLD (default 1.0000 in the target currency), which is the "surplus nobody can explain" signal.

The residue is reported, not auto-posted. Moving it into a rounding account would change the FX holding position that the
nightly revaluation and the realised-P&L cost basis (ADR-007) read, so the posting is a proposal needing accounting
sign-off (docs/case-studies/part-c-analysis.md section 2.4); the measurement makes the amount visible and auditable.
"""

from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal

from sqlalchemy import text

from app import config
from app.services import ops_service

HALF_UNIT = Decimal("0.00005")


def liability_drift(db) -> list[dict]:
    rows = db.execute(text("""
        WITH liab AS (
            SELECT a.currency AS cur,
                   SUM(CASE WHEN l.entry_type = 'CREDIT' THEN l.amount ELSE -l.amount END) AS v
            FROM ledger_entries l JOIN financial_accounts a ON a.id = l.account_id
            JOIN account_catalog c ON c.id = a.catalog_id
            WHERE c.account_code = '2001' AND a.owner_reference = 'NOVAPAY_SYSTEM' GROUP BY a.currency),
        wal AS (
            SELECT a.currency AS cur,
                   SUM(CASE WHEN l.entry_type = 'DEBIT' THEN l.amount ELSE -l.amount END) AS v
            FROM ledger_entries l JOIN financial_accounts a ON a.id = l.account_id
            JOIN account_catalog c ON c.id = a.catalog_id
            WHERE c.account_code IN ('1001', '1002', '1003') AND a.owner_reference <> 'NOVAPAY_SYSTEM' GROUP BY a.currency)
        SELECT COALESCE(liab.cur, wal.cur), COALESCE(liab.v, 0), COALESCE(wal.v, 0)
        FROM liab FULL OUTER JOIN wal ON wal.cur = liab.cur ORDER BY 1""")).all()
    return [{"currency": r[0].strip(), "customer_liability_2001": str(r[1]), "customer_wallets": str(r[2]),
             "drift": str(Decimal(r[1]) - Decimal(r[2]))} for r in rows]


def rounding_residues(db, day: date | None = None, days: int = 1) -> list[dict]:
    """Per-day, per-target-currency residue of the conversions posted in [day - days + 1, day] (UTC); default today."""
    day = day or datetime.now(timezone.utc).date()
    start = datetime.combine(day - timedelta(days=days - 1), time.min, tzinfo=timezone.utc)
    end = datetime.combine(day + timedelta(days=1), time.min, tzinfo=timezone.utc)
    rows = db.execute(text("""
        SELECT (c.created_at AT TIME ZONE 'UTC')::date AS d, c.target_currency AS cur, COUNT(*) AS n,
               SUM(c.gross_target_amount - c.source_amount * c.applied_rate) AS r_gross,
               SUM(c.markup_amount - c.source_amount * c.applied_rate * c.markup_rate) AS r_markup,
               SUM(c.net_target_amount - (c.source_amount * c.applied_rate) * (1 - c.markup_rate)) AS r_net,
               MAX(ABS(c.gross_target_amount - c.source_amount * c.applied_rate)) AS max_gross
        FROM fx_conversions c JOIN journal_transactions j ON j.journal_id = c.journal_id
        WHERE j.status IN ('POSTED', 'REVERSED') AND c.created_at >= :s AND c.created_at < :e
        GROUP BY 1, 2 ORDER BY 1, 2"""), {"s": start, "e": end}).all()
    return [{"date": r[0].isoformat(), "currency": r[1].strip(), "conversions": r[2],
             "residue_gross": format(Decimal(r[3]), "f"), "residue_markup": format(Decimal(r[4]), "f"),
             "residue_net": format(Decimal(r[5]), "f"), "max_single_gross_residue": format(Decimal(r[6]), "f")}
            for r in rows]


def check(db, day: date | None = None, raise_alerts: bool = True) -> dict:
    """Run both checks; returns {"status": OK|ATTENTION, ...}. Alerts are deduplicated per currency and day."""
    day = day or datetime.now(timezone.utc).date()
    drift = liability_drift(db)
    residues = rounding_residues(db, day)
    findings = []
    for d in drift:
        if Decimal(d["drift"]) != 0:
            findings.append({"severity": "CRITICAL", "kind": "LIABILITY_DRIFT", **d})
    for r in residues:
        if Decimal(r["max_single_gross_residue"]) > HALF_UNIT:
            findings.append({"severity": "CRITICAL", "kind": "ROUNDING_BEYOND_HALF_UNIT", **r})
        elif abs(Decimal(r["residue_gross"])) >= config.FX_ROUNDING_ALERT_THRESHOLD:
            findings.append({"severity": "WARNING", "kind": "ROUNDING_RESIDUE_THRESHOLD",
                             "threshold": str(config.FX_ROUNDING_ALERT_THRESHOLD), **r})
    if raise_alerts:
        for f in findings:
            ops_service.raise_alert(db, f["severity"], "FX_HOLDING",
                                    f"{f['kind']} in {f['currency']}: {f.get('drift') or f.get('residue_gross')}",
                                    f, dedupe_key=f"fx-monitor-{f['kind']}-{f['currency']}-{day.isoformat()}")
    return {"status": "ATTENTION" if findings else "OK", "date": day.isoformat(), "liability_drift": drift,
            "rounding_residues": residues, "findings": findings,
            "alert_threshold": str(config.FX_ROUNDING_ALERT_THRESHOLD)}
