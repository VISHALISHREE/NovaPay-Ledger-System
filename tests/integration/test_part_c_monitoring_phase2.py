"""Phase 2 / Part C: automatic detection and early warning.

Case study 1 q2  - an unbalanced end-of-day trial balance pages operations within the job run (minutes, not days).
Case study 2 q3/4 - FX holding discrepancy detection (liability drift is exact; rounding residue is measured against a
                    threshold) with alerts.
Case study 5     - real-time liquidity position, 1 h / 4 h / 24 h outflow/inflow early warning, and the nightly
                    "40 % of deposits withdrawn" stress test with the integrity battery.
"""

import json
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import text

import src.services.scheduled_jobs as jobs
from src import config
from src.database import SessionLocal
from src.services import fx_monitor, liquidity_service, liquidity_stress, ops_jobs, ops_service
from src.services.scheduler_service import run_job
from tests.integration.test_api_transactions import deposit_body, post, withdraw_body
from tests.integration.test_fx import convert, put_rate
from tests.integration.test_scheduled_jobs_p1 import D0, T0, _name, _unbalance_once

READER = "ADMIN_test_reader"
ROOT = next(p for p in Path(__file__).resolve().parents if (p / "scripts" / "ledger_export.py").is_file())


@pytest.fixture(autouse=True)
def _clean_alerts():
    yield
    liquidity_service.invalidate_cache()
    db = SessionLocal()
    try:
        db.execute(text("UPDATE ops_alerts SET status='RESOLVED' WHERE status='OPEN'"))
        db.commit()
    finally:
        db.close()
    ops_service.invalidate_mode_cache()


def open_alerts(category, key_prefix=None):
    db = SessionLocal()
    try:
        rows = db.execute(text("SELECT severity, dedupe_key, details FROM ops_alerts WHERE status='OPEN' AND category = :c"),
                          {"c": category}).all()
    finally:
        db.close()
    return [r for r in rows if key_prefix is None or (r[1] or "").startswith(key_prefix)]


# ================================================= case study 1 q2: trial-balance discrepancy within minutes

def test_unbalanced_end_of_day_trial_balance_raises_a_critical_alert_and_fails_the_job(monkeypatch):
    name = _name()
    _unbalance_once(monkeypatch)
    out = run_job(name, D0, jobs.eod_trial_balance, now=T0)
    assert out.status == "FAILED" and out.reason == "terminal_operator_required"          # still a finding for a human
    alerts = open_alerts("TRIAL_BALANCE", f"trial-balance-{D0.isoformat()}")
    assert alerts and alerts[0][0] == "CRITICAL"


def test_end_of_day_job_is_scheduled_minutes_after_the_cut_off_and_balanced_runs_raise_no_alert():
    spec = jobs.svc.REGISTRY[jobs.EOD_JOB]
    assert spec.default_time == "23:55"                    # 5 minutes before midnight UTC: detected before the next day starts
    name = _name()
    out = run_job(name, D0, jobs.eod_trial_balance, now=T0)
    assert out.status == "SUCCEEDED"
    assert not open_alerts("TRIAL_BALANCE", f"trial-balance-{D0.isoformat()}")


# ================================================= case study 2 q3/q4: FX holding monitor

def test_liability_drift_is_exactly_zero_on_a_consistent_ledger():
    db = SessionLocal()
    try:
        drift = fx_monitor.liability_drift(db)
    finally:
        db.close()
    assert drift and all(Decimal(d["drift"]) == 0 for d in drift)


def test_rounding_residue_is_measured_per_conversion_and_bounded_by_half_a_unit(client, wallet_factory):
    r = put_rate(client, "USD", "INR", "83.4237")
    assert r.status_code == 201
    inr, u1 = wallet_factory(currency="INR", balance="500000")
    usd, u2 = wallet_factory(owner=u1, currency="USD", balance="0")
    for amount in ("12345.67", "999.99", "50001.01"):
        assert convert(client, u1, inr, usd, amount).status_code == 201
    db = SessionLocal()
    try:
        residues = fx_monitor.rounding_residues(db)
    finally:
        db.close()
    usd_row = next(x for x in residues if x["currency"] == "USD")
    assert usd_row["conversions"] >= 3
    assert Decimal(usd_row["max_single_gross_residue"]) <= fx_monitor.HALF_UNIT             # never more than half of the 4th decimal
    # residue_net = residue_gross - residue_markup exactly (net = gross - markup), checked on exact decimals:
    assert Decimal(usd_row["residue_net"]) - (Decimal(usd_row["residue_gross"]) - Decimal(usd_row["residue_markup"])) == 0


def test_monitor_raises_a_warning_when_the_daily_residue_reaches_the_threshold(client, wallet_factory, monkeypatch):
    put_rate(client, "USD", "INR", "83.4237")
    inr, u = wallet_factory(currency="INR", balance="20000")
    usd, _ = wallet_factory(owner=u, currency="USD", balance="0")
    assert convert(client, u, inr, usd, "1234.57").status_code == 201
    monkeypatch.setattr(config, "FX_ROUNDING_ALERT_THRESHOLD", Decimal("0"))
    db = SessionLocal()
    try:
        result = fx_monitor.check(db)
    finally:
        db.close()
    assert result["status"] == "ATTENTION"
    assert any(f["kind"] == "ROUNDING_RESIDUE_THRESHOLD" and f["severity"] == "WARNING" for f in result["findings"])
    assert any(a[0] == "WARNING" for a in open_alerts("FX_HOLDING"))
    monkeypatch.setattr(config, "FX_ROUNDING_ALERT_THRESHOLD", Decimal("1000000"))          # large threshold: no residue finding
    db = SessionLocal()
    try:
        quiet = fx_monitor.check(db, raise_alerts=False)
    finally:
        db.close()
    assert not any(f["kind"] == "ROUNDING_RESIDUE_THRESHOLD" for f in quiet["findings"])


def test_monitor_flags_liability_drift_and_a_rounding_error_beyond_half_a_unit_as_critical(monkeypatch):
    monkeypatch.setattr(fx_monitor, "liability_drift", lambda db: [
        {"currency": "INR", "customer_liability_2001": "105.0000", "customer_wallets": "100.0000", "drift": "5.0000"}])
    monkeypatch.setattr(fx_monitor, "rounding_residues", lambda db, day=None, days=1: [
        {"date": "2031-03-01", "currency": "USD", "conversions": 9, "residue_gross": "0.0010", "residue_markup": "0",
         "residue_net": "0.0010", "max_single_gross_residue": "0.0004"}])
    db = SessionLocal()
    try:
        result = fx_monitor.check(db)
    finally:
        db.close()
    kinds = {f["kind"]: f["severity"] for f in result["findings"]}
    assert kinds == {"LIABILITY_DRIFT": "CRITICAL", "ROUNDING_BEYOND_HALF_UNIT": "CRITICAL"}
    assert len(open_alerts("FX_HOLDING")) == 2


def test_monitor_is_available_to_admins_only_and_as_a_scheduled_job(client):
    assert client.get("/api/v1/admin/fx-monitor", headers={"X-User-Id": "USER_x"}).status_code == 403
    r = client.get("/api/v1/admin/fx-monitor", headers={"X-User-Id": READER})
    assert r.status_code == 200 and r.json()["status"] in ("OK", "ATTENTION")
    assert jobs.FX_MONITOR_JOB in jobs.svc.REGISTRY


# ================================================= case study 5: real-time liquidity

def test_liquidity_position_reflects_a_deposit_and_a_withdrawal_immediately(client, wallet_factory):
    w, u = wallet_factory(currency="INR", balance="0")
    before = liquidity_service.position(SessionLocal(), use_cache=False)
    inr = lambda p: next(c for c in p["currencies"] if c["currency"] == "INR")
    assert post(client, u, deposit_body(w, "50000")).status_code == 201
    assert post(client, u, withdraw_body(w, "20000")).status_code == 201
    db = SessionLocal()
    try:
        after = liquidity_service.position(db, use_cache=False)
    finally:
        db.close()
    d = lambda p, k: Decimal(inr(p)["windows"]["1h"][k])
    assert d(after, "inflow") - d(before, "inflow") == Decimal("50000.0000")
    assert d(after, "outflow") - d(before, "outflow") == Decimal("20000.0000")
    assert Decimal(inr(after)["liability_minus_wallets"]) == 0                  # ADR-006 invariant visible on the dashboard
    assert after["query_ms"] < 1000                                      # a single aggregate query; sub-second on the test ledger
    cached = liquidity_service.position(SessionLocal())
    assert cached["cached"] is True                                      # second call within the TTL costs no query


def test_liquidity_endpoint_is_admin_only(client):
    assert client.get("/api/v1/admin/liquidity", headers={"X-User-Id": "USER_x"}).status_code == 403
    r = client.get("/api/v1/admin/liquidity", headers={"X-User-Id": READER})
    assert r.status_code == 200 and r.json()["currencies"]


def _pos(inflow, outflow, liability="1000000", window="1h"):
    zero = {"inflow": "0", "outflow": "0", "net": "0", "outflow_to_inflow": None, "outflow_to_liability": None}
    w = {k: dict(zero) for k in ("1h", "4h", "24h")}
    inflow_d, outflow_d, liab = Decimal(inflow), Decimal(outflow), Decimal(liability)
    w[window] = {"inflow": inflow, "outflow": outflow, "net": str(inflow_d - outflow_d),
                 "outflow_to_inflow": str(outflow_d / inflow_d) if inflow_d else None,
                 "outflow_to_liability": str(outflow_d / liab)}
    return {"currencies": [{"currency": "INR", "customer_liability_2001": liability, "windows": w}]}


@pytest.mark.parametrize("window,inflow,outflow,expected", [
    ("1h", "10000", "20000", []),                              # ratio 2 < warn 3
    ("1h", "10000", "35000", ["WARNING"]),                     # ratio 3.5 >= warn 3, < crit 5
    ("1h", "10000", "60000", ["CRITICAL"]),                    # ratio 6 >= crit 5
    ("4h", "10000", "25000", ["WARNING"]),                     # 2.5 >= warn 2 (4h)
    ("24h", "100000", "160000", ["WARNING"]),                  # 1.6 >= warn 1.5 (24h)
    ("1h", "0", "20000", ["CRITICAL"]),                        # outflow with no inflow at all
    ("1h", "10000", "5000", []),                               # below LIQUIDITY_MIN_OUTFLOW: a quiet system pages nobody
])
def test_early_warning_thresholds_per_window(window, inflow, outflow, expected):
    pos = _pos(inflow, outflow, window=window)
    findings = [f["severity"] for f in liquidity_service.evaluate(pos) if f["kind"] == "OUTFLOW_INFLOW_RATIO"]
    assert findings == expected


def test_run_on_deposits_is_critical_when_outflow_reaches_40_percent_of_customer_liability():
    findings = liquidity_service.evaluate(_pos("500000", "450000", liability="1000000"))
    assert [f["kind"] for f in findings] == ["RUN_ON_DEPOSITS"] and findings[0]["severity"] == "CRITICAL"
    assert liquidity_service.evaluate(_pos("500000", "350000", liability="1000000")) == []


def test_check_early_warning_raises_deduplicated_alerts(client, wallet_factory, monkeypatch):
    w, u = wallet_factory(currency="INR", balance="0")
    assert post(client, u, deposit_body(w, "30000")).status_code == 201
    assert post(client, u, withdraw_body(w, "15000")).status_code == 201
    monkeypatch.setattr(config, "LIQUIDITY_MIN_OUTFLOW", Decimal("1"))
    monkeypatch.setattr(config, "LIQUIDITY_CRIT_1H", Decimal("0.00001"))
    for _ in range(2):                                                    # repeated checks must not multiply alerts
        db = SessionLocal()
        try:
            r = liquidity_service.check_early_warning(db)
        finally:
            db.close()
    assert r["status"] == "ATTENTION"
    keys = [a[1] for a in open_alerts("LIQUIDITY")]
    assert len(keys) == len(set(keys)) and any("INR-1h-CRITICAL" in k for k in keys)


def test_ops_worker_cycle_runs_the_early_warning_check(monkeypatch):
    monkeypatch.setattr(ops_jobs, "_last_liquidity_check", 0.0)
    assert ops_jobs.liquidity_tick(force=True)["status"] in ("OK", "ATTENTION")
    assert ops_jobs.liquidity_tick() is None                             # throttled until LIQUIDITY_CHECK_SECONDS have passed


# ================================================= case study 5 q3: nightly 40 % withdrawal stress test

def test_nightly_stress_withdraws_40_percent_and_the_integrity_battery_passes(wallet_factory):
    wallets = [wallet_factory(currency="INR", balance="10000") for _ in range(12)]
    ids = [w for w, _ in wallets]
    report = liquidity_stress.run(SessionLocal, Decimal("0.40"), "INR", ids, workers=6, verify_hash_chain=True)
    assert report["wallets"] == 12 and report["requested"] == 12
    assert report["posted"] == 12 and report["unexpected_errors"] == 0
    assert report["passed"] is True, report["integrity"]
    assert report["integrity"]["hash_chain"] == "VERIFIED"
    # each wallet gave up 4,000.00 plus the withdrawal fee; none went negative, all kept their remaining 60 %
    db = SessionLocal()
    try:
        left = [Decimal(db.execute(text("SELECT COALESCE(SUM(CASE WHEN entry_type='DEBIT' THEN amount ELSE -amount END),0) "
                                        "FROM ledger_entries WHERE account_id=:a"), {"a": w}).scalar_one()) for w in ids]
    finally:
        db.close()
    assert all(Decimal("5000") < v <= Decimal("6000") for v in left)
    assert Decimal(report["withdrawn_fraction"]) == Decimal("0.4000")


def test_stress_counts_withdrawals_above_the_per_transaction_limit_as_rejected_by_rule(wallet_factory):
    """A 1,000,000 wallet at 40 % asks for 400,000, above the 200,000 per-transaction maximum: the rule rejects it, the stress
    run reports it as rejected_by_rule (not an unexpected error) and integrity still holds."""
    wid, _ = wallet_factory(currency="INR", balance="1000000")
    r = liquidity_stress.run(SessionLocal, Decimal("0.40"), "INR", [wid], workers=1, verify_hash_chain=False)
    assert r["requested"] == 1 and r["posted"] == 0 and r["rejected_by_rule"] == 1 and r["unexpected_errors"] == 0
    assert r["passed"] is True, r["integrity"]


def test_stress_cli_refuses_without_the_flag_and_on_the_live_database_name():
    env = {**__import__("os").environ}
    out = subprocess.run([sys.executable, str(ROOT / "scripts" / "liquidity_stress.py")], capture_output=True, text=True, env=env)
    assert out.returncode == 2 and json.loads(out.stdout)["refused"] is True
    env["DATABASE_URL"] = "postgresql+psycopg://x:y@127.0.0.1:1/novapay"
    out = subprocess.run([sys.executable, str(ROOT / "scripts" / "liquidity_stress.py"), "--i-know-this-posts-withdrawals"],
                         capture_output=True, text=True, env=env)
    assert out.returncode == 2 and "novapay" in out.stdout
