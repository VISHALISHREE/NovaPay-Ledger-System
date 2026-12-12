"""Phase 1 / Part A1: Chart of Accounts has at least 10 distinct account types incl. contra asset / contra revenue (A1.1, A1.2),
and the reports treat them correctly (contra assets reduce assets, contra revenue reduces revenue)."""

import uuid
from decimal import Decimal

from sqlalchemy import text

from app.database import SessionLocal
from app.services.ledger_service import post_transaction
from tests.test_api_transactions import balance

D = Decimal
ADMIN = "ADMIN:ops"


def test_chart_of_accounts_has_ten_or_more_distinct_account_types():
    db = SessionLocal()
    try:
        pairs = db.execute(text("SELECT DISTINCT account_type, sub_type FROM account_catalog")).all()
        types = {p[0] for p in pairs}
        assert {"ASSET", "LIABILITY", "EQUITY", "REVENUE", "EXPENSE", "CONTRA_ASSET", "CONTRA_REVENUE"} <= types
        assert len(pairs) >= 10, pairs                              # spec A1.2: a minimum of 10 distinct account types
        codes = [r[0] for r in db.execute(text("SELECT account_code FROM account_catalog")).all()]
        assert {"1090", "4090"} <= set(codes)
        assert db.execute(text("SELECT count(*) FROM financial_accounts WHERE account_number IN ('SYS-1090','SYS-4090')")).scalar_one() == 2
    finally:
        db.close()


def _sys(db, code):
    return db.execute(text("SELECT id FROM financial_accounts WHERE account_number = :n"), {"n": f"SYS-{code}"}).scalar_one()


def _report(client, path):
    return client.get(path, headers={"X-User-Id": ADMIN}).json()


def _inr(rep):
    return next(c for c in rep["currencies"] if c["currency"] == "INR")


def test_contra_accounts_reduce_assets_and_revenue_and_every_report_still_balances(client):
    before_bs = _inr(_report(client, "/api/v1/reports/balance-sheet"))
    before_is = _inr(_report(client, "/api/v1/reports/income-statement"))
    db = SessionLocal()
    try:
        # sales return: Dr 4090 (contra revenue) / Cr SYS-1001 (NovaPay's own cash; customer wallets and 2001 stay equal, ADR-006)
        # allowance:    Dr 5001 (expense) / Cr 1090 (contra asset)
        post_transaction(db=db, transaction_type="CONTRA_ADJUSTMENT", idempotency_key=f"contra-{uuid.uuid4().hex}", created_by="TEST",
                         entries=[{"account_id": _sys(db, "4090"), "entry_type": "DEBIT", "amount": "100.00", "currency": "INR", "metadata": {}},
                                  {"account_id": _sys(db, "1001"), "entry_type": "CREDIT", "amount": "100.00", "currency": "INR", "metadata": {}},
                                  {"account_id": _sys(db, "5001"), "entry_type": "DEBIT", "amount": "50.00", "currency": "INR", "metadata": {}},
                                  {"account_id": _sys(db, "1090"), "entry_type": "CREDIT", "amount": "50.00", "currency": "INR", "metadata": {}}],
                         description="contra account demonstration")
    finally:
        db.close()
    bs = _inr(_report(client, "/api/v1/reports/balance-sheet"))
    inc = _inr(_report(client, "/api/v1/reports/income-statement"))
    assert bs["balanced"] is True and D(bs["difference"]) == 0
    assert D(bs["total_assets"]) - D(before_bs["total_assets"]) == D("-150.0000")               # allowance -50 and the INR 100 cash paid out
    assert D(bs["total_liabilities"]) - D(before_bs["total_liabilities"]) == D("0.0000")
    allowance = next(a for a in bs["assets"] if a["account_code"] == "1090")
    assert D(allowance["balance"]) < 0 and allowance["contra"] is True
    assert D(inc["total_revenue"]) - D(before_is["total_revenue"]) == D("-100.0000")           # sales returns REDUCE revenue
    assert D(inc["net_profit"]) - D(before_is["net_profit"]) == D("-150.0000")
    tb = _report(client, "/api/v1/trial-balance")
    assert all(c["balanced"] for c in tb["totals_by_currency"])
    rows = {(a["account_code"]): a for a in tb["accounts"] if a["currency"].strip() == "INR"}
    assert rows["1090"]["account_type"] == "CONTRA_ASSET" and rows["4090"]["account_type"] == "CONTRA_REVENUE"
    s4090 = client.get(f"/api/v1/accounts/{_sys_id()}/balance", headers={"X-User-Id": ADMIN}).json()
    assert D(s4090["balance"]) >= D("100.0000")                                                  # debit-normal contra revenue


def _sys_id():
    db = SessionLocal()
    try:
        return _sys(db, "4090")
    finally:
        db.close()
