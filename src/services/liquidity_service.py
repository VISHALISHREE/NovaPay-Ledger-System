"""Real-time liquidity position and early warning (Part C, case study 5, questions 1 and 4).

Everything is derived from the ledger in one aggregate query per call, so the position is as current as the last commit
(no end-of-day batch). The dashboard result is cached for a very short TTL (LIQUIDITY_CACHE_SECONDS) so a burst of
dashboard refreshes costs one query.

Position per currency: customer liability 2001 (what NovaPay owes customers), the sum of customer wallets (ADR-006:
wallets are ASSET accounts and equal the liability; a non-zero difference is shown), third-party payable 2002 and
settlement pending 1010. The ledger models customer money as wallet balances and has no separate bank-cash account, so
"available cash" is not invented: a deployment that holds funds at a bank reconciles them with the external reconciliation
report (Phase 1) and feeds the bank balance in as an external figure.

Flows: external money movements only - inflow = bank/card deposits, outflow = customer withdrawals and closure sweeps -
over rolling 1 h, 4 h and 24 h windows, measured on the principal lines of customer wallets so fees and internal transfers
are not counted. Early warning compares outflow with inflow per window and with the customer liability:

  outflow / inflow >= warn ratio     -> WARNING     (defaults 3.0 / 2.0 / 1.5 for 1 h / 4 h / 24 h)
  outflow / inflow >= critical ratio -> CRITICAL    (defaults 5.0 / 4.0 / 3.0)
  outflow / liability >= LIQUIDITY_RUN_FRACTION (default 0.40, the SVB-style run scenario) -> CRITICAL
A window is judged only when its outflow is at least LIQUIDITY_MIN_OUTFLOW (a quiet system must not page anyone).
"""

import threading
import time
from decimal import Decimal

from sqlalchemy import text

from src import config
from src.services import ops_service

WINDOWS = (("1h", 60), ("4h", 240), ("24h", 1440))
INFLOW_TYPES = ("CUSTOMER_DEPOSIT", "CUSTOMER_DEPOSIT_CARD")
OUTFLOW_TYPES = ("CUSTOMER_WITHDRAWAL", "ACCOUNT_CLOSURE_SWEEP")

_cache = {"value": None, "at": 0.0}
_lock = threading.Lock()


def _position_rows(db):
    return db.execute(text("""
        SELECT a.currency AS cur,
               CASE WHEN a.owner_reference <> 'NOVAPAY_SYSTEM' THEN 'WALLETS' ELSE c.account_code END AS code,
               SUM(CASE WHEN c.account_code IN ('2001','2002') AND a.owner_reference = 'NOVAPAY_SYSTEM' THEN
                        (CASE WHEN l.entry_type = 'CREDIT' THEN l.amount ELSE -l.amount END)
                        ELSE (CASE WHEN l.entry_type = 'DEBIT' THEN l.amount ELSE -l.amount END) END) AS bal
        FROM ledger_entries l JOIN financial_accounts a ON a.id = l.account_id
        JOIN account_catalog c ON c.id = a.catalog_id
        WHERE (a.owner_reference = 'NOVAPAY_SYSTEM' AND c.account_code IN ('1010','2001','2002'))
           OR (a.owner_reference <> 'NOVAPAY_SYSTEM' AND c.account_code IN ('1001','1002','1003'))
        GROUP BY 1, 2""")).all()


def _flow_rows(db):
    return db.execute(text("""
        SELECT a.currency AS cur, w.label, w.minutes,
               COALESCE(SUM(l.amount) FILTER (WHERE l.entry_type = 'DEBIT'  AND j.transaction_type = ANY(:inn)), 0) AS inflow,
               COALESCE(SUM(l.amount) FILTER (WHERE l.entry_type = 'CREDIT' AND j.transaction_type = ANY(:out)), 0) AS outflow
        FROM ledger_entries l
        JOIN journal_transactions j ON j.journal_id = l.journal_id
        JOIN financial_accounts a ON a.id = l.account_id
        JOIN account_catalog c ON c.id = a.catalog_id
        JOIN (VALUES ('1h', 60), ('4h', 240), ('24h', 1440)) AS w(label, minutes)
          ON j.posted_at >= now() - make_interval(mins => w.minutes)
        WHERE a.owner_reference <> 'NOVAPAY_SYSTEM' AND c.account_code IN ('1001','1002','1003') AND j.status = 'POSTED'
          AND COALESCE(l.metadata->>'component', 'PRINCIPAL') = 'PRINCIPAL'
          AND l.effective_date >= now() - interval '30 days'
          AND j.transaction_type = ANY(:all)
        GROUP BY 1, 2, 3"""), {"inn": list(INFLOW_TYPES), "out": list(OUTFLOW_TYPES),
                               "all": list(INFLOW_TYPES + OUTFLOW_TYPES)}).all()


def position(db, use_cache: bool = True) -> dict:
    now = time.monotonic()
    with _lock:
        if use_cache and _cache["value"] is not None and now - _cache["at"] < config.LIQUIDITY_CACHE_SECONDS:
            return {**_cache["value"], "cached": True}
    started = time.perf_counter()
    cur: dict = {}
    for currency, code, bal in _position_rows(db):
        cur.setdefault(currency.strip(), {})[code] = Decimal(bal)
    flows: dict = {}
    for currency, label, minutes, inflow, outflow in _flow_rows(db):
        flows.setdefault(currency.strip(), {})[label] = (Decimal(inflow), Decimal(outflow))
    out = []
    for currency in sorted(set(cur) | set(flows)):
        p = cur.get(currency, {})
        liability, wallets = p.get("2001", Decimal(0)), p.get("WALLETS", Decimal(0))
        windows = {}
        for label, _ in WINDOWS:
            inflow, outflow = flows.get(currency, {}).get(label, (Decimal(0), Decimal(0)))
            windows[label] = {"inflow": str(inflow), "outflow": str(outflow), "net": str(inflow - outflow),
                              "outflow_to_inflow": (str((outflow / inflow).quantize(Decimal("0.0001"))) if inflow > 0 else None),
                              "outflow_to_liability": (str((outflow / liability).quantize(Decimal("0.0001"))) if liability > 0 else None)}
        out.append({"currency": currency, "customer_liability_2001": str(liability), "customer_wallets": str(wallets),
                    "liability_minus_wallets": str(liability - wallets),
                    "third_party_payable_2002": str(p.get("2002", Decimal(0))),
                    "settlement_pending_1010": str(p.get("1010", Decimal(0))),
                    "windows": windows})
    value = {"as_of": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "currencies": out,
             "query_ms": round((time.perf_counter() - started) * 1000, 2), "cached": False}
    with _lock:
        _cache["value"], _cache["at"] = value, time.monotonic()
    return value


def invalidate_cache():
    with _lock:
        _cache["value"], _cache["at"] = None, 0.0


def evaluate(pos: dict) -> list[dict]:
    """Pure function: early-warning findings for a position (separated so the thresholds are testable)."""
    warn = {"1h": config.LIQUIDITY_WARN_1H, "4h": config.LIQUIDITY_WARN_4H, "24h": config.LIQUIDITY_WARN_24H}
    crit = {"1h": config.LIQUIDITY_CRIT_1H, "4h": config.LIQUIDITY_CRIT_4H, "24h": config.LIQUIDITY_CRIT_24H}
    findings = []
    for c in pos["currencies"]:
        for label, w in c["windows"].items():
            outflow, inflow = Decimal(w["outflow"]), Decimal(w["inflow"])
            if outflow < config.LIQUIDITY_MIN_OUTFLOW:
                continue
            ratio = (outflow / inflow) if inflow > 0 else None
            if ratio is None or ratio >= crit[label]:
                level = "CRITICAL"
            elif ratio >= warn[label]:
                level = "WARNING"
            else:
                level = None
            if level:
                findings.append({"severity": level, "currency": c["currency"], "window": label, "outflow": str(outflow),
                                 "inflow": str(inflow), "ratio": None if ratio is None else str(ratio.quantize(Decimal("0.0001"))),
                                 "kind": "OUTFLOW_INFLOW_RATIO"})
            to_liab = w["outflow_to_liability"]
            if to_liab is not None and Decimal(to_liab) >= config.LIQUIDITY_RUN_FRACTION:
                findings.append({"severity": "CRITICAL", "currency": c["currency"], "window": label, "outflow": str(outflow),
                                 "ratio": to_liab, "kind": "RUN_ON_DEPOSITS"})
    return findings


def check_early_warning(db, raise_alerts: bool = True) -> dict:
    pos = position(db, use_cache=False)
    findings = evaluate(pos)
    if raise_alerts:
        for f in findings:
            ops_service.raise_alert(db, f["severity"], "LIQUIDITY",
                                    f"{f['kind']} {f['currency']} {f['window']}: outflow {f['outflow']} ratio {f['ratio']}",
                                    f, dedupe_key=f"liquidity-{f['kind']}-{f['currency']}-{f['window']}-{f['severity']}")
    return {"status": "ATTENTION" if findings else "OK", "findings": findings, "position": pos}
