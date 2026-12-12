"""Nightly liquidity stress test (Part C, case study 5, question 3).

Scenario: a run on the bank. A fraction (default 40 %) of every selected customer wallet is withdrawn through the REAL
posting engine, concurrently, then the integrity battery is run:

  * every withdrawal either posts or is refused by a stated business rule (limits, fees) - never a 5xx/unexpected error;
  * no customer wallet is negative;
  * the trial balance balances in every currency;
  * ADR-006: customer liability account 2001 equals the sum of customer wallets, per currency;
  * the hash chain verifies (optional, because it is O(entries); on by default for the nightly run on a restored copy).

It posts real journals, so it must only be run against a restored copy or a test database, never against production data
(the CLI requires an explicit --i-know-this-posts-withdrawals flag and refuses a database named "novapay").
"""

import time
from concurrent.futures import ThreadPoolExecutor
from decimal import ROUND_DOWN, Decimal
from uuid import uuid4

from sqlalchemy import text

from app.errors import ApiError
from app.services import fx_monitor
from app.services.audit_service import verify_chain
from app.services.trial_balance_service import generate_trial_balance
from app.services.transaction_executor import process_transaction


def select_wallets(db, currency: str = "INR", account_ids: list[int] | None = None) -> list[dict]:
    rows = db.execute(text("""
        SELECT a.id, a.owner_reference,
               SUM(CASE WHEN l.entry_type = 'DEBIT' THEN l.amount ELSE -l.amount END) AS bal
        FROM financial_accounts a JOIN account_catalog c ON c.id = a.catalog_id
        JOIN ledger_entries l ON l.account_id = a.id
        WHERE c.account_code IN ('1001','1002','1003') AND a.owner_reference <> 'NOVAPAY_SYSTEM'
          AND a.currency = :cur AND a.status = 'ACTIVE' AND (CAST(:ids AS bigint[]) IS NULL OR a.id = ANY(CAST(:ids AS bigint[])))
        GROUP BY a.id, a.owner_reference HAVING SUM(CASE WHEN l.entry_type = 'DEBIT' THEN l.amount ELSE -l.amount END) > 0
        ORDER BY a.id"""), {"cur": currency, "ids": account_ids}).all()
    return [{"account_id": r[0], "owner": r[1], "balance": Decimal(r[2])} for r in rows]


def integrity_battery(db, verify_hash_chain: bool = True) -> dict:
    out = {}
    tb = generate_trial_balance(db)
    out["trial_balance_balanced"] = bool(tb["balanced"]) and all(c["difference"] == "0.0000" for c in tb["totals_by_currency"])
    drift = fx_monitor.liability_drift(db)
    out["liability_equals_wallets"] = all(Decimal(d["drift"]) == 0 for d in drift)
    out["liability_drift"] = drift
    out["negative_wallets"] = db.execute(text("""
        SELECT COUNT(*) FROM (
          SELECT l.account_id FROM ledger_entries l JOIN financial_accounts a ON a.id = l.account_id
          JOIN account_catalog c ON c.id = a.catalog_id
          WHERE c.account_code IN ('1001','1002','1003') AND a.owner_reference <> 'NOVAPAY_SYSTEM'
          GROUP BY l.account_id HAVING SUM(CASE WHEN l.entry_type = 'DEBIT' THEN l.amount ELSE -l.amount END) < 0) n""")).scalar_one()
    if verify_hash_chain:
        chain = verify_chain(db)
        out["hash_chain"] = chain["status"]
        out["hash_chain_entries"] = chain["verified_entries"]
    out["passed"] = (out["trial_balance_balanced"] and out["liability_equals_wallets"] and out["negative_wallets"] == 0
                     and out.get("hash_chain", "VERIFIED") == "VERIFIED")
    return out


def run(session_factory, fraction: Decimal = Decimal("0.40"), currency: str = "INR", account_ids: list[int] | None = None,
        workers: int = 8, verify_hash_chain: bool = True) -> dict:
    """Withdraw `fraction` of each selected wallet's balance concurrently, then run the integrity battery."""
    if not (Decimal(0) < fraction <= Decimal(1)):
        raise ValueError("fraction must be in (0, 1]")
    db = session_factory()
    try:
        wallets = select_wallets(db, currency, account_ids)
        before = sum((w["balance"] for w in wallets), Decimal(0))
    finally:
        db.close()
    jobs = []
    for w in wallets:
        amount = (w["balance"] * fraction).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
        if amount > 0:
            jobs.append((w, amount))

    def withdraw(job):
        w, amount = job
        body = {"transaction_type": "CUSTOMER_WITHDRAWAL",
                "payload": {"account_id": w["account_id"], "amount": str(amount), "currency": currency,
                            "beneficiary_verified": True, "beneficiary_reference": "STRESS"}}
        try:
            process_transaction(w["owner"], f"stress-{uuid4().hex}", body)
            return ("POSTED", amount, None)
        except ApiError as exc:
            if exc.status >= 500:
                return ("ERROR", amount, f"{exc.status} {exc.error_type}")
            return ("REJECTED", amount, exc.error_type)
        except Exception as exc:                                  # noqa: BLE001
            return ("ERROR", amount, type(exc).__name__)

    started = time.perf_counter()
    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(withdraw, jobs))
    seconds = time.perf_counter() - started
    posted = [r for r in results if r[0] == "POSTED"]
    rejected = [r for r in results if r[0] == "REJECTED"]
    errors = [r for r in results if r[0] == "ERROR"]
    db = session_factory()
    try:
        battery = integrity_battery(db, verify_hash_chain)
    finally:
        db.close()
    withdrawn = sum((r[1] for r in posted), Decimal(0))
    return {"scenario": f"{fraction * 100:.0f}% of customer balances withdrawn", "currency": currency, "wallets": len(wallets),
            "balance_before": str(before), "requested": len(jobs), "posted": len(posted), "rejected_by_rule": len(rejected),
            "rejection_reasons": sorted({r[2] for r in rejected}), "unexpected_errors": len(errors),
            "error_detail": sorted({r[2] for r in errors}), "withdrawn": str(withdrawn),
            "withdrawn_fraction": str((withdrawn / before).quantize(Decimal("0.0001"))) if before else None,
            "seconds": round(seconds, 2), "throughput_per_second": round(len(jobs) / seconds, 1) if seconds else None,
            "integrity": battery, "passed": bool(battery["passed"]) and not errors}
