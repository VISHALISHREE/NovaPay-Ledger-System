"""Stage 7: statements, CSV, income statement, balance sheet, snapshots,
reconciliation and currency exposure.

Reports are checked against INDEPENDENT computations (raw SQL / plain Python),
not against themselves. Tests that need corrupt data insert it inside a
transaction that is always rolled back (raw ledger inserts use
OVERRIDING SYSTEM VALUE so the chain_position sequence is never consumed).
"""

import csv
import io
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from src.database import SessionLocal
from src.services import report_service, snapshot_service
from src.services.trial_balance_service import reconcile_snapshots
from tests.conftest import new_key
from tests.integration.test_api_transactions import balance, deposit_body, p2p_body, post
from tests.integration.test_fx import put_rate
from tests.integration.test_refunds import pay, refund
from tests.integration.test_transaction_types import ADMIN, make_campaign, tx

A = {"X-User-Id": ADMIN}
D = Decimal


def now():
    return datetime.now(timezone.utc)


def stmt(client, account, user=ADMIN, **params):
    return client.get(f"/api/v1/accounts/{account}/statement", params=params,
                      headers={"X-User-Id": user} if user else {})


def fund(client, account, owner, amount):
    r = post(client, owner, deposit_body(account, amount))
    assert r.status_code == 201, r.text


def money(s):
    return D(s)


# ============================================================ statements

def test_empty_account_statement(client, wallet_factory):
    w, u = wallet_factory()
    r = stmt(client, w, u)
    assert r.status_code == 200
    b = r.json()
    assert b["opening_balance"] == b["closing_balance"] == "0.0000"
    assert b["entries"] == [] and b["pagination"]["total_entries"] == 0
    assert b["pagination"]["total_pages"] == 0
    assert b["account"]["normal_side"] == "DEBIT"          # wallet stays ASSET


def test_running_balance_and_pagination_continuity(client, wallet_factory):
    w, u = wallet_factory()
    other, ou = wallet_factory()
    fund(client, w, u, "1000.00")
    fund(client, w, u, "250.50")
    assert post(client, u, p2p_body(w, other, "100.25")).status_code == 201
    fund(client, w, u, "0.07")
    assert post(client, u, p2p_body(w, other, "50.00")).status_code == 201

    full = stmt(client, w, u, page_size=200).json()
    assert len(full["entries"]) == 5
    # independent recomputation in Python from the returned debit/credit columns
    run = D(full["opening_balance"])
    for e in full["entries"]:
        run += D(e["debit"] or 0) - D(e["credit"] or 0)       # ASSET: debit-normal
        assert e["running_balance"] == format(run, ".4f")
    # 1000 + 250.50 - 100.25 + 0.07 - 50 = 1100.32 (exact Decimal arithmetic)
    assert full["closing_balance"] == format(run, ".4f") == "1100.3200"
    assert D(full["closing_balance"]) == balance(client, w)

    # page through with size 2: each page continues from the previous page
    prev_close, seen, page = None, [], 1
    while True:
        p = stmt(client, w, u, page=page, page_size=2).json()
        if prev_close is not None:
            assert p["page_opening_balance"] == prev_close
        assert p["opening_balance"] == full["opening_balance"]
        assert p["closing_balance"] == full["closing_balance"]
        seen += p["entries"]
        prev_close = p["page_closing_balance"]
        if page >= p["pagination"]["total_pages"]:
            break
        page += 1
    assert seen == full["entries"]                  # stable ordering, no dupes/gaps
    assert prev_close == full["closing_balance"]
    assert page == 3                                # 5 entries / size 2


def test_pagination_boundaries(client, wallet_factory):
    w, u = wallet_factory()
    for _ in range(3):
        fund(client, w, u, "10")
    exact = stmt(client, w, u, page_size=3).json()
    assert exact["pagination"]["total_pages"] == 1 and len(exact["entries"]) == 3
    beyond = stmt(client, w, u, page=2, page_size=3).json()
    assert beyond["entries"] == [] and beyond["pagination"]["total_entries"] == 3
    assert beyond["page_opening_balance"] == beyond["page_closing_balance"]
    one = stmt(client, w, u, page_size=1, page=3).json()
    assert len(one["entries"]) == 1 and one["entries"][0]["running_balance"] == "30.0000"
    for bad in ({"page": 0}, {"page_size": 0}, {"page_size": 201}, {"page": "x"}):
        assert stmt(client, w, u, **bad).status_code == 422


def test_date_boundaries_opening_and_closing(client, wallet_factory):
    w, u = wallet_factory()
    fund(client, w, u, "100")
    fund(client, w, u, "50")
    today = now().date().isoformat()
    tomorrow = (now() + timedelta(days=1)).date().isoformat()
    yesterday = (now() - timedelta(days=1)).date().isoformat()

    inside = stmt(client, w, u, start_date=today, end_date=today).json()
    assert inside["opening_balance"] == "0.0000"
    assert inside["closing_balance"] == "150.0000" and len(inside["entries"]) == 2

    future = stmt(client, w, u, start_date=tomorrow).json()      # opening = all history
    assert future["opening_balance"] == future["closing_balance"] == "150.0000"
    assert future["entries"] == []

    past = stmt(client, w, u, end_date=yesterday).json()
    assert past["opening_balance"] == past["closing_balance"] == "0.0000"

    # a datetime boundary splits the history between the two deposits
    first_ts = stmt(client, w, u).json()["entries"][0]["date"]
    split = datetime.fromisoformat(first_ts) + timedelta(microseconds=1)
    after = stmt(client, w, u, start_date=split.isoformat()).json()
    assert after["opening_balance"] == "100.0000"
    assert after["closing_balance"] == "150.0000"
    assert after["entries"][0]["running_balance"] == "150.0000"


@pytest.mark.parametrize("params,code", [
    ({"start_date": "nope"}, 400), ({"end_date": "2026-99-99"}, 400),
    ({"start_date": "2026-12-05", "end_date": "2026-12-01"}, 422),
])
def test_statement_bad_dates(client, wallet_factory, params, code):
    w, u = wallet_factory()
    assert stmt(client, w, u, **params).status_code == code


def test_statement_authorisation(client, wallet_factory):
    w, u = wallet_factory(balance="5")
    assert stmt(client, w, user=None).status_code == 401
    assert stmt(client, w, "USER_someone_else").status_code == 403
    assert stmt(client, w, u).status_code == 200
    assert stmt(client, w, ADMIN).status_code == 200
    assert stmt(client, 99999999, ADMIN).status_code == 404
    sys_2001 = _sys_id("SYS-2001")
    assert stmt(client, sys_2001, u).status_code == 403          # system acct
    assert client.get(f"/api/v1/accounts/{w}/statement.csv").status_code == 401


def _sys_id(number):
    db = SessionLocal()
    try:
        return db.execute(text("SELECT id FROM financial_accounts WHERE account_number=:n"),
                          {"n": number}).scalar_one()
    finally:
        db.close()


def test_system_account_statements_use_their_normal_side(client):
    for number, side in (("SYS-2001", "CREDIT"), ("SYS-1001", "DEBIT")):
        acct = _sys_id(number)
        s = stmt(client, acct, ADMIN, page_size=5).json()
        assert s["account"]["normal_side"] == side
        assert s["closing_balance"] == client.get(
            f"/api/v1/accounts/{acct}/balance", headers={"X-User-Id": "ADMIN_test_reader"}).json()["balance"]


def test_statement_after_refund_and_reversal(client, wallet_factory):
    w, u, original = pay(client, wallet_factory)            # 1000 + 20 fee
    assert refund(client, original, "500", fee_policy="PROPORTIONAL").status_code == 201
    r = post(client, ADMIN, deposit_body(w, "100"))
    assert r.status_code == 201
    rev = client.post(f"/api/v1/transactions/{r.json()['journal_id']}/reversal",
                      json={"reason": "stage7"},
                      headers={"X-User-Id": ADMIN, "X-Idempotency-Key": new_key()})
    assert rev.status_code in (200, 201), rev.text

    s = stmt(client, w, u, page_size=200).json()
    run = D(0)
    for e in s["entries"]:
        run += D(e["debit"] or 0) - D(e["credit"] or 0)
        assert e["running_balance"] == format(run, ".4f")
    assert D(s["closing_balance"]) == balance(client, w) == run
    kinds = {e["transaction_type"] for e in s["entries"]}
    assert {"REFUND_PARTIAL", "REVERSAL", "MERCHANT_PAYMENT_QR"} <= kinds | {"REFUND"}


def test_statement_fx_conversion_in_both_currencies(client, wallet_factory):
    assert put_rate(client, "USD", "INR", "83.42").status_code == 201
    usd, u = wallet_factory(currency="USD", balance="100")
    inr, _ = wallet_factory(owner=u)
    r = tx(client, u, "FX_CONVERSION", {"source_account_id": usd, "target_account_id": inr,
                                        "amount": "100", "purpose_code": "TRAVEL"})
    assert r.status_code == 201
    s_usd, s_inr = stmt(client, usd, u).json(), stmt(client, inr, u).json()
    assert s_usd["account"]["currency"] == "USD" and s_usd["closing_balance"] == "0.0000"
    assert s_inr["account"]["currency"] == "INR" and s_inr["closing_balance"] == "8300.2900"
    assert s_inr["entries"][-1]["transaction_type"] == "FX_CONVERSION"


# ================================================================== CSV

def parse_csv(body):
    return list(csv.reader(io.StringIO(body)))


def test_csv_export_matches_json_and_keeps_four_decimals(client, wallet_factory):
    w, u = wallet_factory()
    fund(client, w, u, "100")
    fund(client, w, u, "0.07")
    assert post(client, u, p2p_body(w, wallet_factory()[0], "30.5")).status_code == 201

    r = client.get(f"/api/v1/accounts/{w}/statement.csv", headers={"X-User-Id": u})
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/csv")
    assert "attachment" in r.headers["content-disposition"]
    rows = parse_csv(r.text)
    assert rows[0] == ["transaction_date", "transaction_id", "description",
                       "reference_id", "debit", "credit", "running_balance", "currency"]
    js = stmt(client, w, u, page_size=200).json()
    assert len(rows) - 1 == js["pagination"]["total_entries"] == 3
    for row, e in zip(rows[1:], js["entries"]):
        assert row[1] == e["journal_id"] and row[6] == e["running_balance"]
        assert row[4] == (e["debit"] or "") and row[5] == (e["credit"] or "")
        assert row[7] == "INR"
        for cell in (row[4], row[5], row[6]):
            assert cell == "" or len(cell.split(".")[1]) == 4
    assert rows[-1][6] == js["closing_balance"] == "69.5700"


def test_csv_escaping_and_formula_injection(client, wallet_factory):
    from src.services.ledger_service import post_transaction
    w, u = wallet_factory()
    liability = _sys_id("SYS-2001")
    nasty = 'Rent, "Q1"\nline2'
    for i, narrative in enumerate((nasty, "=HYPERLINK(\"http://x\")", "+1+1", "@cmd", "-5")):
        db = SessionLocal()
        try:
            post_transaction(
                db=db, transaction_type="CUSTOMER_DEPOSIT",
                idempotency_key=f"csv-{uuid.uuid4().hex}-{i}",
                entries=[{"account_id": w, "entry_type": "DEBIT", "amount": "1.0000",
                          "currency": "INR", "narrative": narrative, "metadata": {}},
                         {"account_id": liability, "entry_type": "CREDIT", "amount": "1.0000",
                          "currency": "INR", "metadata": {}}],
                created_by="CSV_TEST")
        finally:
            db.close()
    body = client.get(f"/api/v1/accounts/{w}/statement.csv", headers={"X-User-Id": u}).text
    rows = parse_csv(body)
    descs = [r[2] for r in rows[1:]]
    assert nasty in descs                                  # round-trips through csv
    for d in descs:
        assert not d.startswith(("=", "+", "@", "-")), d   # neutralised
    assert any(d.startswith("'=HYPERLINK") for d in descs)
    assert len(rows) == 6


def test_csv_date_filter_and_empty(client, wallet_factory):
    w, u = wallet_factory()
    empty = client.get(f"/api/v1/accounts/{w}/statement.csv", headers={"X-User-Id": u})
    assert parse_csv(empty.text) == [["transaction_date", "transaction_id", "description",
                                      "reference_id", "debit", "credit",
                                      "running_balance", "currency"]]
    fund(client, w, u, "5")
    tomorrow = (now() + timedelta(days=1)).date().isoformat()
    r = client.get(f"/api/v1/accounts/{w}/statement.csv", headers={"X-User-Id": u},
                   params={"start_date": tomorrow})
    assert len(parse_csv(r.text)) == 1
    assert client.get(f"/api/v1/accounts/{w}/statement.csv", headers={"X-User-Id": u},
                      params={"start_date": "bad"}).status_code == 400


def test_csv_row_limit(client, wallet_factory, monkeypatch):
    w, u = wallet_factory()
    for _ in range(3):
        fund(client, w, u, "1")
    monkeypatch.setattr(report_service, "CSV_ROW_LIMIT", 2)
    r = client.get(f"/api/v1/accounts/{w}/statement.csv", headers={"X-User-Id": u})
    assert r.status_code == 422


# ============================================================ balance history

def test_balance_history_matches_ledger(client, wallet_factory):
    w, u = wallet_factory()
    fund(client, w, u, "40")
    now_bal = client.get(f"/api/v1/accounts/{w}/balance-history",
                         params={"as_of_date": (now() + timedelta(days=1)).date().isoformat()},
                         headers={"X-User-Id": u}).json()
    assert now_bal["balance"] == "40.0000" == format(balance(client, w), ".4f")
    assert now_bal["source"] == "ledger_entries"
    old = client.get(f"/api/v1/accounts/{w}/balance-history",
                     params={"as_of_date": "2000-01-01"}, headers={"X-User-Id": u}).json()
    assert old["balance"] == "0.0000" and old["entry_count"] == 0
    assert client.get(f"/api/v1/accounts/{w}/balance-history",
                      headers={"X-User-Id": u}).status_code == 422       # required
    assert client.get(f"/api/v1/accounts/{w}/balance-history",
                      params={"as_of_date": "x"}, headers={"X-User-Id": u}).status_code == 400


# ======================================================== income statement

def raw_pnl(db, start, end):
    """Independent P&L by account type straight from the tables."""
    rows = db.execute(text("""
        SELECT ac.account_type, fa.currency,
               SUM(CASE WHEN l.entry_type='CREDIT' THEN l.amount ELSE -l.amount END)
        FROM ledger_entries l JOIN journal_transactions j USING (journal_id)
        JOIN financial_accounts fa ON fa.id = l.account_id
        JOIN account_catalog ac ON ac.id = fa.catalog_id
        WHERE j.status='POSTED' AND ac.account_type IN ('REVENUE','EXPENSE','CONTRA_REVENUE')
          AND (CAST(:s AS timestamptz) IS NULL OR l.effective_date >= CAST(:s AS timestamptz))
          AND (CAST(:e AS timestamptz) IS NULL OR l.effective_date <= CAST(:e AS timestamptz))
        GROUP BY 1, 2"""), {"s": start, "e": end}).all()
    out = {}
    for typ, cur, net_credit in rows:
        cur = cur.strip()
        o = out.setdefault(cur, {"revenue": D(0), "expenses": D(0)})
        if typ in ("REVENUE", "CONTRA_REVENUE"):        # contra revenue (sales returns) is a debit-normal reduction of revenue
            o["revenue"] += net_credit
        else:
            o["expenses"] += -net_credit
    return out


def ptl(client, **params):
    r = client.get("/api/v1/reports/income-statement", params=params, headers=A)
    assert r.status_code == 200, r.text
    return {c["currency"]: c for c in r.json()["currencies"]}


def test_income_statement_matches_independent_sql(client, funded_wallets):
    got = ptl(client)
    db = SessionLocal()
    try:
        expected = raw_pnl(db, None, None)
    finally:
        db.close()
    assert set(got) == set(expected)
    for cur, e in expected.items():
        assert D(got[cur]["total_revenue"]) == e["revenue"]
        assert D(got[cur]["total_expenses"]) == e["expenses"]
        assert D(got[cur]["net_profit"]) == e["revenue"] - e["expenses"]
        assert got[cur]["result"] in ("PROFIT", "LOSS", "BREAKEVEN")


def test_income_statement_window_fees_expenses_and_reversal(client, wallet_factory):
    t0 = now().isoformat()
    w, u, original = pay(client, wallet_factory, amount="1000")        # fee 20 -> 4001
    code = make_campaign("CASHBACK")
    cbk = tx(client, ADMIN, "CASHBACK_CREDIT", {"account_id": w, "campaign_code": code,
                                                "amount": "30", "currency": "INR"})
    assert cbk.status_code == 201
    t1 = now().isoformat()
    inr = ptl(client, start_date=t0, end_date=t1)["INR"]
    revenue = {x["account_code"]: D(x["balance"]) for x in inr["revenue"]}
    expenses = {x["account_code"]: D(x["balance"]) for x in inr["expenses"]}
    assert revenue["4001"] == D("20.0000")
    assert expenses["5002"] == D("30.0000")                 # cashback expense
    assert D(inr["net_profit"]) == D("20") - D("30") and inr["result"] == "LOSS"
    assert all(x["holder"] == "NOVAPAY" for x in inr["revenue"] + inr["expenses"])

    # reversing the payment removes its fee revenue inside a later window
    t2 = now()
    rev = client.post(f"/api/v1/transactions/{original}/reversal", json={"reason": "p&l"},
                      headers={"X-User-Id": ADMIN, "X-Idempotency-Key": new_key()})
    assert rev.status_code in (200, 201), rev.text
    after = ptl(client, start_date=t2.isoformat())["INR"]
    rev4001 = {x["account_code"]: D(x["balance"]) for x in after["revenue"]}["4001"]
    assert rev4001 == D("-20.0000")                         # exact offset


def test_income_statement_fx_markup_and_empty_window(client, wallet_factory):
    assert put_rate(client, "USD", "INR", "83.42").status_code == 201
    t0 = now().isoformat()
    usd, u = wallet_factory(currency="USD", balance="100")
    inr, _ = wallet_factory(owner=u)
    assert tx(client, u, "FX_CONVERSION", {"source_account_id": usd, "target_account_id": inr,
                                           "amount": "100", "purpose_code": "TRAVEL"}).status_code == 201
    inr_rev = {x["account_code"]: D(x["balance"])
               for x in ptl(client, start_date=t0)["INR"]["revenue"]}
    assert inr_rev["4003"] == D("41.7100")
    future = (now() + timedelta(days=30)).date().isoformat()
    assert ptl(client, start_date=future) == {}              # nothing in window


def test_income_statement_validation_and_auth(client):
    u = "/api/v1/reports/income-statement"
    assert client.get(u).status_code == 401
    assert client.get(u, headers={"X-User-Id": "USER_x"}).status_code == 403
    assert client.get(u, params={"start_date": "x"}, headers=A).status_code == 400
    assert client.get(u, params={"start_date": "2026-12-05", "end_date": "2026-12-01"},
                      headers=A).status_code == 422


# ============================================================ balance sheet

def bsheet(client, **params):
    r = client.get("/api/v1/reports/balance-sheet", params=params, headers=A)
    assert r.status_code == 200, r.text
    return r.json()


def test_balance_sheet_balances_per_currency_and_keeps_wallets_as_assets(client, wallet_factory):
    wallet_factory(balance="500")
    wallet_factory(currency="USD", balance="20")
    bs = bsheet(client)
    assert bs["balanced"] is True
    cur = {c["currency"]: c for c in bs["currencies"]}
    assert {"INR", "USD"} <= set(cur)
    for c in cur.values():
        assert c["difference"] == "0.0000" and c["balanced"]
        assert D(c["total_liabilities"]) + D(c["total_equity"]) == D(c["total_liabilities_and_equity"])
        assert D(c["total_assets"]) == D(c["total_liabilities_and_equity"])
    wallets = [x for x in cur["INR"]["assets"] if x["account_code"] == "1001"
               and x["holder"] == "CUSTOMER"]
    assert wallets and wallets[0]["account_type"] == "ASSET"
    assert not any(x["account_code"] == "1001" for x in cur["INR"]["liabilities"])
    mirror = [x for x in cur["INR"]["liabilities"] if x["account_code"] == "2001"]
    assert mirror and D(mirror[0]["balance"]) >= D(wallets[0]["balance"])


def test_balance_sheet_matches_trial_balance(client, funded_wallets):
    bs = {c["currency"]: c for c in bsheet(client)["currencies"]}
    tb = client.get("/api/v1/trial-balance", params={"as_of_date": now().date().isoformat()}, headers={"X-User-Id": "ADMIN_test_reader"}).json()
    assert tb["balanced"]
    for cur, c in bs.items():
        assets = sum(D(a["balance"]) for a in tb["accounts"]
                     if a["currency"] == cur and a["account_type"] == "ASSET")
        contra = sum(D(a["balance"]) for a in tb["accounts"]
                     if a["currency"] == cur and a["account_type"] == "CONTRA_ASSET")     # credit-normal: reduces assets
        assert assets - contra == D(c["total_assets"])


def test_balance_sheet_as_of_dates(client, wallet_factory):
    wallet_factory(balance="10")
    old = bsheet(client, as_of_date="2000-01-01")
    assert old["currencies"] == [] and old["balanced"] is True
    cur = {c["currency"]: c for c in bsheet(client, as_of_date=(now() + timedelta(days=2)).date().isoformat())["currencies"]}
    assert D(cur["INR"]["total_assets"]) > 0
    assert client.get("/api/v1/reports/balance-sheet", params={"as_of_date": "zz"},
                      headers=A).status_code == 400


def test_balance_sheet_auth(client):
    u = "/api/v1/reports/balance-sheet"
    assert client.get(u).status_code == 401
    assert client.get(u, headers={"X-User-Id": "USER_x"}).status_code == 403


def test_balance_sheet_includes_unclosed_earnings(client, wallet_factory):
    before = {c["currency"]: c for c in bsheet(client)["currencies"]}["INR"]
    pay(client, wallet_factory, amount="1000")              # +20 fee revenue
    after = {c["currency"]: c for c in bsheet(client)["currencies"]}["INR"]
    assert D(after["current_earnings_unclosed"]) - D(before["current_earnings_unclosed"]) == D("20")
    assert after["difference"] == "0.0000"


# -------------------------------------------------- rolled-back fixtures

@pytest.fixture
def rb():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.rollback()
        db.close()


_POS = iter(range(910_000_000, 910_100_000))


def raw_journal_with(db, lines, currency="INR"):
    j = db.execute(text("""INSERT INTO journal_transactions
        (transaction_type, idempotency_key, created_by, status, posted_at)
        VALUES ('TEST', :k, 'stage7-test', 'POSTED', now()) RETURNING journal_id"""),
        {"k": f"s7-{uuid.uuid4().hex}"}).scalar_one()
    for account_id, kind, amount, cur in lines:
        db.execute(text("""INSERT INTO ledger_entries
            (journal_id, account_id, entry_type, amount, currency, created_by,
             effective_date, hash, previous_hash, idempotency_key, chain_position, metadata)
            OVERRIDING SYSTEM VALUE
            VALUES (:j, :a, :k, :amt, :c, 'stage7-test', now(), repeat('b',64), NULL,
                    :ik, :p, '{}')"""),
            {"j": j, "a": account_id, "k": kind, "amt": amount, "c": cur,
             "ik": f"s7e-{uuid.uuid4().hex}", "p": next(_POS)})
    return j


def test_unposted_journals_are_excluded_from_every_report(rb, wallet_factory):
    """DRAFT journals with entries (possible only via raw SQL) must never
    reach any report. Built in a rolled-back transaction."""
    w, _ = wallet_factory()
    rev = rb.execute(text("""SELECT fa.id FROM financial_accounts fa
        JOIN account_catalog ac ON ac.id = fa.catalog_id
        WHERE ac.account_code='4001' AND fa.currency='INR' LIMIT 1""")).scalar_one()
    before_pnl = report_service.income_statement(rb)
    before_bs = report_service.balance_sheet(rb)
    j = rb.execute(text("""INSERT INTO journal_transactions
        (transaction_type, idempotency_key, created_by, status)
        VALUES ('TEST', :k, 'stage7-test', 'DRAFT') RETURNING journal_id"""),
        {"k": f"s7-{uuid.uuid4().hex}"}).scalar_one()
    for acct, kind in ((w, "DEBIT"), (rev, "CREDIT")):
        rb.execute(text("""INSERT INTO ledger_entries
            (journal_id, account_id, entry_type, amount, currency, created_by,
             effective_date, hash, previous_hash, idempotency_key, chain_position, metadata)
            OVERRIDING SYSTEM VALUE
            VALUES (:j, :a, :k, 777, 'INR', 'stage7-test', now(), repeat('c',64), NULL,
                    :ik, :p, '{}')"""),
            {"j": j, "a": acct, "k": kind, "ik": f"s7d-{uuid.uuid4().hex}", "p": next(_POS)})
    assert report_service.income_statement(rb) == before_pnl
    assert (report_service.balance_sheet(rb)["currencies"]
            == before_bs["currencies"])
    assert report_service.balance_as_of(rb, w)["balance"] == "0.0000"
    assert report_service.account_statement(rb, w)["entries"] == []
    assert len(parse_csv(report_service.statement_csv(rb, w))) == 1   # header only


# ============================================================ reconciliation

def test_reconciliation_clean_on_real_ledger(client, funded_wallets):
    r = client.get("/api/v1/trial-balance/reconciliation", headers={"X-User-Id": "ADMIN_test_reader"}).json()
    assert r["status"] == "OK" and r["currency_mismatches"] == 0
    assert r["snapshot_mismatches"] == [] and r["ledger_trial_balance_balanced"]


def test_reconciliation_detects_unbalanced_ledger_fixture(rb):
    inr = _sys_id("SYS-2001")
    raw_journal_with(rb, [(inr, "DEBIT", "100", "INR"), (inr, "CREDIT", "90", "INR")])
    out = reconcile_snapshots(rb)
    assert out["status"] == "DISCREPANCY"
    assert out["ledger_trial_balance_balanced"] is False
    bad = [t for t in out["totals_by_currency"] if t["currency"] == "INR"][0]
    assert bad["difference"] == "10.0000" and bad["balanced"] is False
    # the same data also surfaces in the balance sheet equation
    assert report_service.balance_sheet(rb)["balanced"] is False


def test_reconciliation_detects_currency_mismatch(rb):
    acct = _sys_id("SYS-2001")                               # an INR account
    raw_journal_with(rb, [(acct, "DEBIT", "5", "USD"), (acct, "CREDIT", "5", "USD")])
    out = reconcile_snapshots(rb)
    assert out["currency_mismatches"] == 2 and out["status"] == "DISCREPANCY"


def test_reconciliation_detects_missing_and_inconsistent_snapshot(rb, wallet_factory):
    wallet, _ = wallet_factory(balance="50")
    rb.execute(text("DELETE FROM balance_snapshots WHERE account_id = :a"), {"a": wallet})
    out = reconcile_snapshots(rb)
    row = [m for m in out["snapshot_mismatches"] if m["account_id"] == wallet][0]
    assert out["status"] == "DISCREPANCY"
    assert row["snapshot_entries"] == 0 and row["ledger_entries"] == 1
    assert row["ledger_debits"] == "50.0000" and row["snapshot_debits"] == "0.0000"
    rb.rollback()

    rb.execute(text("UPDATE balance_snapshots SET total_credits = total_credits + 1 "
                    "WHERE account_id = :a"), {"a": wallet})
    out = reconcile_snapshots(rb)
    assert [m["account_id"] for m in out["snapshot_mismatches"]] == [wallet]


def test_trial_balance_per_account_and_ledger_wins_over_snapshots(client, wallet_factory):
    w, u = wallet_factory(balance="75")
    rows = client.get("/api/v1/reports/account-balances", headers=A,
                      params={"holder": "CUSTOMER", "account_code": "1001", "page_size": 500}).json()
    assert rows["total_accounts"] >= 1
    ledger = client.get(f"/api/v1/accounts/{w}/balance", headers={"X-User-Id": "ADMIN_test_reader"}).json()["balance"]
    # the snapshot cache and the as-of ledger path agree
    snap = client.get("/api/v1/trial-balance", headers={"X-User-Id": "ADMIN_test_reader"}).json()
    led = client.get("/api/v1/trial-balance",
                     params={"as_of_date": (now() + timedelta(days=1)).date().isoformat()}, headers={"X-User-Id": "ADMIN_test_reader"}).json()
    assert snap["totals_by_currency"] == led["totals_by_currency"]
    assert ledger == "75.0000"


# ========================================================= account balances

def test_account_balances_report(client, wallet_factory):
    w, u = wallet_factory(balance="12.34")
    r = client.get("/api/v1/reports/account-balances", headers=A,
                   params={"holder": "NOVAPAY", "currency": "INR", "page_size": 500}).json()
    codes = {a["account_code"] for a in r["accounts"]}
    assert "2001" in codes and all(a["holder"] == "NOVAPAY" for a in r["accounts"])
    liab = [a for a in r["accounts"] if a["account_code"] == "2001"][0]
    assert liab["balance_side"] == "CREDIT"
    p1 = client.get("/api/v1/reports/account-balances", headers=A,
                    params={"holder": "CUSTOMER", "page": 1, "page_size": 2}).json()
    p2 = client.get("/api/v1/reports/account-balances", headers=A,
                    params={"holder": "CUSTOMER", "page": 2, "page_size": 2}).json()
    assert {a["account_id"] for a in p1["accounts"]}.isdisjoint(a["account_id"] for a in p2["accounts"])
    assert client.get("/api/v1/reports/account-balances").status_code == 401
    assert client.get("/api/v1/reports/account-balances", headers=A,
                      params={"holder": "BOGUS"}).status_code == 422


# ================================================================ snapshots

def mk_snapshot(client):
    r = client.post("/api/v1/reports/snapshots", headers=A)
    assert r.status_code in (200, 201), r.text
    return r.json()


def test_snapshot_lifecycle_and_duplicate_protection(client, wallet_factory):
    w, u = wallet_factory(balance="100")                 # ensure new ledger activity
    s1 = mk_snapshot(client)
    assert s1["created"] is True
    again = mk_snapshot(client)                           # nothing changed since
    assert again["created"] is False and again["snapshot_id"] == s1["snapshot_id"]

    # lines mirror the ledger; the wallet's line equals its ledger totals
    one = client.get(f"/api/v1/reports/snapshots/{s1['snapshot_id']}", headers=A,
                     params={"account_id": w}).json()
    assert one["total_lines"] == 1 and one["lines"][0]["total_debits"] == "100.0000"
    assert one["chain_position"] == s1["chain_position"]
    assert client.get(f"/api/v1/reports/snapshots/{s1['snapshot_id']}/verify",
                      headers=A).json()["status"] == "CONSISTENT"

    # more activity -> a NEW snapshot; the old one is unchanged and still verifies
    fund(client, w, u, "25")
    s2 = mk_snapshot(client)
    assert s2["created"] and s2["chain_position"] > s1["chain_position"]
    old = client.get(f"/api/v1/reports/snapshots/{s1['snapshot_id']}", headers=A,
                     params={"account_id": w}).json()
    assert old["lines"][0]["total_debits"] == "100.0000"
    new = client.get(f"/api/v1/reports/snapshots/{s2['snapshot_id']}", headers=A,
                     params={"account_id": w}).json()
    assert new["lines"][0]["total_debits"] == "125.0000"
    for s in (s1, s2):
        v = client.get(f"/api/v1/reports/snapshots/{s['snapshot_id']}/verify", headers=A)
        assert v.status_code == 200 and v.json()["authoritative_source"] == "ledger_entries"

    lst = client.get("/api/v1/reports/snapshots", headers=A, params={"page_size": 2}).json()
    assert lst["snapshots"][0]["chain_position"] >= lst["snapshots"][-1]["chain_position"]
    assert lst["total"] >= 2


def test_snapshot_is_immutable():
    db = SessionLocal()
    try:
        sid = db.execute(text("SELECT snapshot_id FROM balance_snapshot_sets LIMIT 1")).scalar()
        if sid is None:
            pytest.skip("no snapshot exists yet")
        for sql in ("UPDATE balance_snapshot_sets SET created_by='x' WHERE snapshot_id=:i",
                    "DELETE FROM balance_snapshot_sets WHERE snapshot_id=:i",
                    "UPDATE balance_snapshot_lines SET total_debits=0 WHERE snapshot_id=:i",
                    "DELETE FROM balance_snapshot_lines WHERE snapshot_id=:i"):
            with pytest.raises(DBAPIError):
                db.execute(text(sql), {"i": sid})
            db.rollback()
    finally:
        db.close()


def test_concurrent_snapshot_creation_creates_exactly_one(client, wallet_factory):
    wallet_factory(balance="3")                             # new head position
    with ThreadPoolExecutor(6) as ex:
        res = list(ex.map(lambda _: client.post("/api/v1/reports/snapshots", headers=A), range(6)))
    assert {r.status_code for r in res} <= {200, 201}
    assert sum(r.status_code == 201 for r in res) == 1
    assert len({r.json()["snapshot_id"] for r in res}) == 1


def test_snapshot_verification_detects_a_wrong_snapshot(rb):
    """A snapshot whose numbers disagree with the ledger is reported (and the
    ledger is still the authority). Built inside a rolled-back transaction."""
    sid = rb.execute(text("""INSERT INTO balance_snapshot_sets
        (chain_position, chain_hash, account_count, created_by)
        VALUES (900000001, NULL, 1, 'stage7-test') RETURNING snapshot_id""")).scalar_one()
    acct = _sys_id("SYS-2001")
    rb.execute(text("""INSERT INTO balance_snapshot_lines
        (snapshot_id, account_id, currency, total_debits, total_credits, entry_count)
        VALUES (:s, :a, 'INR', 1, 1, 1)"""), {"s": sid, "a": acct})
    out = snapshot_service.verify_snapshot(rb, sid)
    assert out["status"] == "INCONSISTENT"
    assert any(m["account_id"] == acct for m in out["mismatches"])


def test_snapshot_api_validation_and_auth(client):
    s = "/api/v1/reports/snapshots"
    assert client.post(s).status_code == 401
    assert client.post(s, headers={"X-User-Id": "USER_x"}).status_code == 403
    assert client.get(s, headers={"X-User-Id": "USER_x"}).status_code == 403
    assert client.get(f"{s}/not-a-uuid", headers=A).status_code == 422
    assert client.get(f"{s}/{uuid.uuid4()}", headers=A).status_code == 404
    assert client.get(f"{s}/{uuid.uuid4()}/verify", headers=A).status_code == 404
    assert client.get(s, headers=A, params={"page": 0}).status_code == 422


# =============================================================== exposure

def test_exposure_values_rates_and_holder_split(client, wallet_factory):
    assert put_rate(client, "USD", "INR", "83.42").status_code == 201
    wallet_factory(currency="USD", balance="25")
    body = client.get("/api/v1/reports/currency-exposure", headers={"X-User-Id": "ADMIN_test_reader"}).json()
    cur = {c["currency"]: c for c in body["currencies"]}
    usd = cur["USD"]
    assert usd["rate_status"] == "VALID" and usd["rate_to_inr"] == "83.42000000"

    # independent: customer-held USD only (system accounts excluded)
    db = SessionLocal()
    try:
        cust = db.execute(text("""
            SELECT COALESCE(SUM(CASE WHEN l.entry_type='DEBIT' THEN l.amount ELSE -l.amount END),0)
            FROM ledger_entries l JOIN journal_transactions j USING (journal_id)
            JOIN financial_accounts fa ON fa.id = l.account_id
            JOIN account_catalog ac ON ac.id = fa.catalog_id
            WHERE j.status='POSTED' AND fa.currency='USD'
              AND fa.owner_reference <> 'NOVAPAY_SYSTEM'
              AND ac.account_code IN ('1001','1002','1003')""")).scalar_one()
    finally:
        db.close()
    assert D(usd["customer_balances"]) == D(cust)
    assert D(usd["inr_equivalent"]) == (D(cust) * D("83.42")).quantize(D("0.0001"))
    assert cur["INR"]["rate_to_inr"] == "1" and cur["INR"]["rate_status"] == "BASE"
    total = sum(D(c["inr_equivalent"]) for c in cur.values() if c["inr_equivalent"])
    assert D(body["total_customer_exposure_inr"]) == total


def test_exposure_stale_rate_is_reported_not_guessed(client, wallet_factory):
    wallet_factory(currency="USD", balance="10")
    old = now() - timedelta(hours=5)
    r = put_rate(client, "USD", "INR", "99", captured_at=old.isoformat(),
                 valid_from=(now() + timedelta(seconds=0)).isoformat())
    assert r.status_code == 201
    try:
        usd = {c["currency"]: c for c in
               client.get("/api/v1/reports/currency-exposure", headers={"X-User-Id": "ADMIN_test_reader"}).json()["currencies"]}["USD"]
        assert usd["rate_status"] == "STALE_RATE"
        assert usd["rate_to_inr"] is None and usd["inr_equivalent"] is None
    finally:
        assert put_rate(client, "USD", "INR", "83.42").status_code == 201
    usd = {c["currency"]: c for c in
           client.get("/api/v1/reports/currency-exposure", headers={"X-User-Id": "ADMIN_test_reader"}).json()["currencies"]}["USD"]
    assert usd["rate_status"] == "VALID"


def test_exposure_missing_pair_is_reported(client, wallet_factory):
    wallet_factory(currency="EUR", balance="7")
    eur = {c["currency"]: c for c in
           client.get("/api/v1/reports/currency-exposure", headers={"X-User-Id": "ADMIN_test_reader"}).json()["currencies"]}.get("EUR")
    if eur is None:
        pytest.skip("EUR not configured")
    assert eur["rate_status"] in ("VALID", "RATE_NOT_FOUND", "STALE_RATE")
    if eur["rate_status"] != "VALID":
        assert eur["inr_equivalent"] is None


# ========================================================== decimal safety

def test_reports_return_strings_with_four_decimals_never_floats(client, wallet_factory):
    w, u = wallet_factory(balance="0.10")
    fund(client, w, u, "0.20")                               # 0.1 + 0.2 must be 0.3 exactly
    s = stmt(client, w, u).json()
    assert s["closing_balance"] == "0.3000"
    assert all(isinstance(e["running_balance"], str) for e in s["entries"])
    bs = client.get("/api/v1/reports/balance-sheet", headers=A).json()
    for c in bs["currencies"]:
        for key in ("total_assets", "total_liabilities", "total_equity", "difference"):
            assert isinstance(c[key], str) and len(c[key].split(".")[1]) == 4


# ============================================ specification parameter names

def test_statement_accepts_spec_from_and_to_parameters(client, wallet_factory):
    w, u = wallet_factory()
    fund(client, w, u, "10.00")
    base = client.get(f"/api/v1/accounts/{w}/statement", headers={"X-User-Id": u},
                      params={"start_date": "2000-01-01", "end_date": "2999-01-01"})
    spec = client.get(f"/api/v1/accounts/{w}/statement", headers={"X-User-Id": u},
                      params={"from": "2000-01-01", "to": "2999-01-01"})
    assert base.status_code == spec.status_code == 200
    assert spec.json()["entries"] == base.json()["entries"] and len(spec.json()["entries"]) == 1
    future = client.get(f"/api/v1/accounts/{w}/statement", headers={"X-User-Id": u},
                        params={"from": "2998-01-01", "to": "2999-01-01"})
    assert future.json()["entries"] == []
    csv = client.get(f"/api/v1/accounts/{w}/statement.csv", headers={"X-User-Id": u},
                     params={"from": "2998-01-01", "to": "2999-01-01"})
    assert csv.status_code == 200 and len(csv.text.strip().splitlines()) == 1     # header only


def test_audit_verify_accepts_spec_from_date_and_to_date(client):
    h = {"X-User-Id": "ADMIN:auditor"}
    r = client.get("/api/v1/audit/verify", headers=h, params={"from_date": "2000-01-01", "to_date": "2999-01-01"})
    assert r.status_code == 200 and r.json()["status"] == "VERIFIED"
    bad = client.get("/api/v1/audit/verify", headers=h, params={"from_date": "2999-01-01", "to_date": "2000-01-01"})
    assert bad.status_code == 422
