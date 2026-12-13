"""End-of-day merchant settlement run (spec B6 scenario 1).

Position of a merchant (per currency) = everything NOT YET settled:
  payments    POSTED, un-reversed MERCHANT_PAYMENT_QR / _ONLINE journals (the 2002 PRINCIPAL credit, merchant_id in its metadata)
  returns     POSTED, un-reversed chargeback / refund journals that debit 2002 against one of the merchant's payments (even a
              payment that was settled earlier: that return nets against the next settlement)
  gross G     sum of payments;  returns C;  payable P = G - C
  fee F       SETTLEMENT_FEE_RATE x G;  GST T = SETTLEMENT_GST_RATE x F;  net N = P - F - T
If N < 0 the merchant owes more than it earns today: nothing is paid, the items stay unsettled and are picked up by the next
run, i.e. the negative net is CARRIED FORWARD (reported as such). Otherwise one journal per merchant/currency is posted:
  Dr 2002 P                    payable to the merchant cleared
  Dr 1040 P  /  Cr 1010 P      pending-settlement funds collected into bank clearing
  Cr 1040 N                    Merchant bank transfer (outgoing)
  Cr 4001 F                    platform transaction fee deducted from the settlement
  Cr 2020 T                    GST deducted from the settlement (separate line)
Every settled journal is recorded in settlement_items (UNIQUE journal_id), so it can never be settled twice.
The trial balance is generated BEFORE and AFTER the run and both must balance.
"""

import hashlib
import json
import logging
from datetime import date, datetime, timezone
from decimal import Decimal

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from src import config
from src.errors import ApiError, business_rule, not_found
from src.services import ops_service
from src.services.trial_balance_service import generate_trial_balance

logger = logging.getLogger("novapay.settlement")
Q4 = Decimal("0.0001")


def f4(v):
    return format(Decimal(v).quantize(Q4), "f")


# Unsettled payment journals: merchant_id from the 2002 PRINCIPAL credit line
_PAYMENTS_SQL = """
SELECT j.journal_id, l.metadata->>'merchant_id' AS merchant_id, trim(l.currency) AS currency, l.amount
FROM ledger_entries l
JOIN journal_transactions j ON j.journal_id = l.journal_id
JOIN financial_accounts f ON f.id = l.account_id
JOIN account_catalog c ON c.id = f.catalog_id
WHERE c.account_code = '2002' AND l.entry_type = 'CREDIT' AND j.status = 'POSTED'
  AND j.transaction_type IN ('MERCHANT_PAYMENT_QR', 'MERCHANT_PAYMENT_ONLINE')
  AND l.metadata->>'component' = 'PRINCIPAL' AND l.metadata ? 'merchant_id'
  AND NOT EXISTS (SELECT 1 FROM journal_transactions r WHERE r.transaction_type = 'REVERSAL' AND r.status = 'POSTED' AND r.reference_id = j.journal_id)
  AND NOT EXISTS (SELECT 1 FROM settlement_items s WHERE s.journal_id = j.journal_id)
"""

# Unsettled returns (chargebacks / refunds) against a merchant payment; the merchant comes from the ORIGINAL payment journal
_RETURNS_SQL = """
SELECT j.journal_id, o_l.metadata->>'merchant_id' AS merchant_id, trim(l.currency) AS currency, SUM(l.amount) AS amount
FROM ledger_entries l
JOIN journal_transactions j ON j.journal_id = l.journal_id
JOIN financial_accounts f ON f.id = l.account_id
JOIN account_catalog c ON c.id = f.catalog_id
JOIN journal_transactions o ON o.journal_id = l.reference_id AND o.transaction_type IN ('MERCHANT_PAYMENT_QR', 'MERCHANT_PAYMENT_ONLINE')
JOIN LATERAL (SELECT metadata FROM ledger_entries x WHERE x.journal_id = o.journal_id AND x.metadata ? 'merchant_id' LIMIT 1) o_l ON TRUE
WHERE c.account_code = '2002' AND l.entry_type = 'DEBIT' AND j.status = 'POSTED'
  AND j.transaction_type IN ('CHARGEBACK', 'REFUND_FULL', 'REFUND_PARTIAL')
  AND NOT EXISTS (SELECT 1 FROM journal_transactions r WHERE r.transaction_type = 'REVERSAL' AND r.status = 'POSTED' AND r.reference_id = j.journal_id)
  AND NOT EXISTS (SELECT 1 FROM settlement_items s WHERE s.journal_id = j.journal_id)
GROUP BY j.journal_id, o_l.metadata->>'merchant_id', trim(l.currency)
"""


def merchant_position(db, merchant_id, currency):
    """Everything unsettled for one merchant/currency, plus the settlement arithmetic."""
    pays = [r for r in db.execute(text(_PAYMENTS_SQL)).mappings().all()
            if r["merchant_id"] == merchant_id and r["currency"] == currency]
    rets = [r for r in db.execute(text(_RETURNS_SQL)).mappings().all()
            if r["merchant_id"] == merchant_id and r["currency"] == currency]
    gross = sum((Decimal(r["amount"]) for r in pays), Decimal(0))
    returns = sum((Decimal(r["amount"]) for r in rets), Decimal(0))
    payable = gross - returns
    fee = (gross * config.SETTLEMENT_FEE_RATE).quantize(Q4)
    gst = (fee * config.SETTLEMENT_GST_RATE).quantize(Q4)
    net = payable - fee - gst
    return {"merchant_id": merchant_id, "currency": currency, "gross": gross, "returns": returns, "payable": payable,
            "fee": fee, "gst": gst, "net": net,
            "items": [{"journal_id": r["journal_id"], "kind": "PAYMENT", "amount": Decimal(r["amount"])} for r in pays]
                     + [{"journal_id": r["journal_id"], "kind": "RETURN", "amount": Decimal(r["amount"])} for r in rets]}


def candidates(db):
    """(merchant_id, currency) pairs with anything unsettled."""
    seen = set()
    for sql in (_PAYMENTS_SQL, _RETURNS_SQL):
        for r in db.execute(text(sql)).mappings().all():
            if r["merchant_id"]:
                seen.add((r["merchant_id"], r["currency"]))
    return sorted(seen)


def settlement_reference(run_date, run_id, merchant_id, currency):
    h = hashlib.sha1(f"{run_id}:{merchant_id}:{currency}".encode()).hexdigest()[:10].upper()
    return f"SETL-{run_date:%Y%m%d}-{h}"


def _tb_summary(db):
    tb = generate_trial_balance(db, as_of=datetime.now(timezone.utc))
    db.rollback()
    return {"balanced": all(c["balanced"] for c in tb["totals_by_currency"]),
            "currencies": [{k: c[k] for k in ("currency", "total_debits", "total_credits", "difference", "balanced")}
                           for c in tb["totals_by_currency"]],
            "as_of": tb["as_of_date"]}


def run_settlement(run_date: date, actor: str):
    """Run the daily settlement (idempotent per date: a COMPLETED run is returned as it was). Returns the report."""
    from src.database import SessionLocal
    from src.services.transaction_executor import process_transaction

    db = SessionLocal()
    try:
        existing = db.execute(text("SELECT run_id, status FROM settlement_runs WHERE run_date = :d AND status IN ('RUNNING','COMPLETED')"),
                              {"d": run_date}).first()
        if existing:
            if existing[1] == "COMPLETED":
                return report(db, existing[0])
            raise business_rule("SETTLEMENT_RUNNING", "TXN_4057", "A settlement run for this date is already in progress.",
                                {"run_id": str(existing[0])})
        try:
            run_id = db.execute(text("INSERT INTO settlement_runs (run_date, started_by) VALUES (:d, :a) RETURNING run_id"),
                                {"d": run_date, "a": actor}).scalar_one()
            db.commit()
        except IntegrityError:                      # another process just created the run for this date
            db.rollback()
            other = db.execute(text("SELECT run_id, status FROM settlement_runs WHERE run_date = :d AND status IN ('RUNNING','COMPLETED')"),
                               {"d": run_date}).first()
            if other and other[1] == "COMPLETED":
                return report(db, other[0])
            raise business_rule("SETTLEMENT_RUNNING", "TXN_4057", "A settlement run for this date is already in progress.",
                                {"run_id": str(other[0]) if other else None})
        try:
            before = _tb_summary(db)
            db.execute(text("UPDATE settlement_runs SET trial_balance_before = CAST(:t AS jsonb) WHERE run_id = :r"),
                       {"t": json.dumps(before), "r": run_id})
            db.commit()
            settled = carried = 0
            for merchant_id, currency in candidates(db):
                db.rollback()
                try:
                    process_transaction(actor, f"settlement-{run_id}-{merchant_id}-{currency}", {
                        "transaction_type": "MERCHANT_SETTLEMENT",
                        "payload": {"run_id": str(run_id), "merchant_id": merchant_id, "currency": currency}})
                    settled += 1
                except ApiError as exc:
                    if exc.code != "TXN_4056":
                        raise
                    d = exc.details
                    name = db.execute(text("SELECT name FROM merchants WHERE merchant_id = :m"), {"m": merchant_id}).scalar()
                    db.execute(text("""INSERT INTO settlement_lines (run_id, merchant_id, merchant_name, currency, gross_amount, returns_netted,
                                       fee_amount, gst_amount, net_amount, status, detail)
                                       VALUES (:r, :m, :n, :c, :g, :ret, :f, :t, :net, 'CARRIED_FORWARD', :d)"""),
                               {"r": run_id, "m": merchant_id, "n": name, "c": currency, "g": d["gross"], "ret": d["returns"],
                                "f": d["fee"], "t": d["gst"], "net": d["net"],
                                "d": "negative net settlement carried forward to the next day's settlement"})
                    db.commit()
                    carried += 1
            after = _tb_summary(db)
            ok = before["balanced"] and after["balanced"]
            summary = {"merchants_settled": settled, "merchants_carried_forward": carried, "trial_balance_balanced": ok}
            db.execute(text("""UPDATE settlement_runs SET status = :s, completed_at = now(), trial_balance_after = CAST(:t AS jsonb),
                               summary = CAST(:m AS jsonb) WHERE run_id = :r"""),
                       {"s": "COMPLETED" if ok else "FAILED", "t": json.dumps(after), "m": json.dumps(summary), "r": run_id})
            db.commit()
            if not ok:
                ops_service.raise_alert(db, "CRITICAL", "SETTLEMENT_TRIAL_BALANCE",
                                        f"Settlement run {run_id} finished with an unbalanced trial balance.", {"run_id": str(run_id)},
                                        dedupe_key=f"settlement-tb:{run_id}")
        except Exception:
            db.rollback()
            db.execute(text("UPDATE settlement_runs SET status = 'FAILED', completed_at = now() WHERE run_id = :r"), {"r": run_id})
            db.commit()
            raise
        return report(db, run_id)
    finally:
        db.close()


def report(db, run_id):
    """The Settlement Report: merchant name, gross transaction amount, fee deducted, GST, net settlement, settlement reference."""
    run = db.execute(text("SELECT * FROM settlement_runs WHERE run_id = :r"), {"r": run_id}).mappings().first()
    if run is None:
        raise not_found("SETTLEMENT_RUN_NOT_FOUND", "Settlement run not found.")
    lines = db.execute(text("""SELECT merchant_id, merchant_name, currency, gross_amount, returns_netted, fee_amount, gst_amount, net_amount,
                               status, settlement_reference, journal_id, detail FROM settlement_lines WHERE run_id = :r
                               ORDER BY merchant_id, currency"""), {"r": run_id}).mappings().all()
    out, totals = [], {}
    for l in lines:
        out.append({"merchant_id": l["merchant_id"], "merchant_name": l["merchant_name"], "currency": l["currency"].strip(),
                    "gross_amount": f4(l["gross_amount"]), "returns_netted": f4(l["returns_netted"]), "fee_deducted": f4(l["fee_amount"]),
                    "gst": f4(l["gst_amount"]), "net_settlement": f4(l["net_amount"]), "status": l["status"],
                    "settlement_reference": l["settlement_reference"], "journal_id": str(l["journal_id"]) if l["journal_id"] else None,
                    "detail": l["detail"]})
        t = totals.setdefault(l["currency"].strip(), {"gross": Decimal(0), "fee": Decimal(0), "gst": Decimal(0), "net_paid": Decimal(0)})
        if l["status"] == "SETTLED":
            t["gross"] += l["gross_amount"]; t["fee"] += l["fee_amount"]; t["gst"] += l["gst_amount"]; t["net_paid"] += l["net_amount"]
    return {"run_id": str(run["run_id"]), "run_date": run["run_date"].isoformat(), "status": run["status"],
            "started_by": run["started_by"], "completed_at": run["completed_at"].isoformat() if run["completed_at"] else None,
            "trial_balance": {"before": run["trial_balance_before"], "after": run["trial_balance_after"]},
            "summary": run["summary"], "lines": out,
            "totals": {c: {k: f4(v) for k, v in t.items()} for c, t in totals.items()}}


def report_csv(rep):
    import csv, io
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\r\n")
    w.writerow(["merchant_name", "merchant_id", "currency", "gross_transaction_amount", "returns_netted", "fee_deducted", "gst",
                "net_settlement", "status", "settlement_reference"])
    for l in rep["lines"]:
        w.writerow([_safe(l["merchant_name"]), l["merchant_id"], l["currency"], l["gross_amount"], l["returns_netted"], l["fee_deducted"],
                    l["gst"], l["net_settlement"], l["status"], l["settlement_reference"] or ""])
    return buf.getvalue()


def _safe(v):
    v = v or ""
    return "'" + v if v[:1] in ("=", "+", "-", "@", "\t", "\r") else v
