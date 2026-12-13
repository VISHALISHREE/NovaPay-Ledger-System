"""scripts/trial_balance.py: balanced, unbalanced and multi-currency verification, JSON output and exit codes.

The script reuses trial_balance_service.generate_trial_balance and anomaly_service's UNBALANCED_JOURNAL check, so these tests
prove the wiring (per-currency reporting, journal listing, exit codes), not a second calculation. Imbalances are inserted inside
a transaction that is always rolled back (the immutable ledger is never changed), exactly like test_audit_stage6.py.
"""

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from app.database import SessionLocal
from tests.integration.test_audit_stage6 import _entry, _journal, _sys_account

ROOT = next(p for p in Path(__file__).resolve().parents if (p / "scripts" / "trial_balance.py").is_file())
SCRIPT = ROOT / "scripts" / "trial_balance.py"


@pytest.fixture(scope="module")
def cli():
    spec = importlib.util.spec_from_file_location("trial_balance_cli", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def db():
    session = SessionLocal()
    try:
        yield session
    finally:
        session.rollback()
        session.close()


def by_currency(result):
    return {c["currency"]: c for c in result["currencies"]}


def post_pair(db, account, currency, debit, credit):
    journal = _journal(db)
    _entry(db, journal, account, "DEBIT", debit, currency=currency)
    _entry(db, journal, account, "CREDIT", credit, currency=currency)
    return journal


def test_balanced_ledger_reports_every_currency_balanced(cli, db):
    post_pair(db, _sys_account(db, "SYS-2001"), "INR", "100", "100")
    post_pair(db, _sys_account(db, "SYS-1002"), "USD", "50", "50")
    result = cli.verify(db)
    assert result["status"] == "BALANCED"
    rows = by_currency(result)
    assert rows["INR"]["balanced"] and rows["USD"]["balanced"]
    assert all(c["difference"] == "0.0000" for c in result["currencies"])
    assert result["unbalanced_journals"]["count"] == 0
    assert result["source"] == "ledger_entries"                      # computed from the ledger, not the snapshot cache


def test_unbalanced_journal_is_flagged_only_in_its_currency(cli, db):
    post_pair(db, _sys_account(db, "SYS-2001"), "INR", "100", "100")
    bad = post_pair(db, _sys_account(db, "SYS-1002"), "USD", "100", "90")
    result = cli.verify(db)
    assert result["status"] == "UNBALANCED"
    rows = by_currency(result)
    assert rows["INR"]["balanced"] is True
    assert rows["USD"]["balanced"] is False and rows["USD"]["difference"] == "10.0000"
    listed = result["unbalanced_journals"]
    assert listed["count"] == 1
    assert listed["samples"][0]["journal_id"] == str(bad) and listed["samples"][0]["currency"] == "USD"


def test_multi_currency_imbalances_are_reported_separately(cli, db):
    j_inr = post_pair(db, _sys_account(db, "SYS-2001"), "INR", "75", "70")
    j_usd = post_pair(db, _sys_account(db, "SYS-1002"), "USD", "20", "30")
    result = cli.verify(db)
    rows = by_currency(result)
    assert result["status"] == "UNBALANCED"
    assert rows["INR"]["difference"] == "5.0000" and rows["USD"]["difference"] == "-10.0000"
    assert {s["journal_id"] for s in result["unbalanced_journals"]["samples"]} == {str(j_inr), str(j_usd)}
    assert result["unbalanced_journals"]["count"] == 2


def test_journal_sample_limit_does_not_change_the_count(cli, db):
    for _ in range(3):
        post_pair(db, _sys_account(db, "SYS-2001"), "INR", "10", "9")
    result = cli.verify(db, journal_sample=1)
    assert result["unbalanced_journals"]["count"] == 3 and len(result["unbalanced_journals"]["samples"]) == 1


def test_command_line_balanced_run_exits_zero_with_json():
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, [str(ROOT / "backend"), str(ROOT), os.environ.get("PYTHONPATH")]))}
    done = subprocess.run([sys.executable, str(SCRIPT), "--json"], capture_output=True, text=True, env=env, timeout=120)
    assert done.returncode == 0, done.stdout + done.stderr
    body = json.loads(done.stdout)
    assert body["status"] == "BALANCED" and body["currencies"]
    assert "postgresql" not in done.stdout + done.stderr                 # the connection URL is never printed


def test_exit_code_is_one_when_verification_fails(cli, monkeypatch, capsys):
    monkeypatch.setattr(cli, "verify", lambda db, as_of=None, journal_sample=25: {
        "status": "UNBALANCED", "as_of": "x", "source": "ledger_entries", "accounts": 0,
        "currencies": [{"currency": "USD", "total_debits": "5.0000", "total_credits": "4.0000",
                        "difference": "1.0000", "balanced": False}],
        "unbalanced_journals": {"count": 1, "samples": [{"journal_id": "j", "currency": "USD", "debits": "5", "credits": "4"}]}})
    assert cli.main([]) == 1
    out = capsys.readouterr().out
    assert "UNBALANCED" in out and "NO" in out and "journal j USD" in out


def test_exit_code_is_two_for_usage_errors(cli, monkeypatch, capsys):
    assert cli.main(["--as-of", "not-a-date"]) == 2
    monkeypatch.delenv("DATABASE_URL")
    assert cli.main([]) == 2
    assert "DATABASE_URL is not set" in capsys.readouterr().err
