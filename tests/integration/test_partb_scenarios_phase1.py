"""Phase 1 / Part B scenario walkthroughs (spec B6): scenario 3 (loan overdue + prepayment) and scenario 4 (account closure with
outstanding obligations). Scenarios 1 and 2 are in test_settlement_phase1.py and test_remittance_phase1.py."""

import uuid
from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from src import config
from src.database import SessionLocal
from src.services.transactions import loans
from src.services.transactions.common import add_months
from tests.conftest import new_key
from tests.integration.test_api_transactions import assert_balanced, balance, deposit_body, post
from tests.integration.test_fx import put_rate
from tests.integration.test_transaction_types import ADMIN, disburse, err_type, grant, qr, tx

D = Decimal


def sys_balance(client, code):
    db = SessionLocal()
    try:
        acct = db.execute(text("SELECT id FROM financial_accounts WHERE account_number = :n"), {"n": f"SYS-{code}"}).scalar_one()
    finally:
        db.close()
    return D(client.get(f"/api/v1/accounts/{acct}/balance", headers={"X-User-Id": ADMIN}).json()["balance"])


# ====================================================================== scenario 3: loan EMI, overdue penalty, prepayment

def _deepa(client, wallet_factory):
    wallet, owner = wallet_factory()
    r = tx(client, ADMIN, "LOAN_DISBURSEMENT", disburse(wallet, principal="200000", annual_rate="0.14", tenor_months=24))
    assert r.status_code == 201, r.text
    assert post(client, ADMIN, deposit_body(wallet, "100000")).status_code == 201     # wallet can fund the catch-up
    loan_id = r.json()["journal_id"]
    db = SessionLocal()
    try:
        disbursed = db.execute(text("SELECT effective_date::date FROM ledger_entries WHERE journal_id = :j LIMIT 1"), {"j": loan_id}).scalar_one()
    finally:
        db.close()
    return wallet, owner, loan_id, disbursed


def _expected_schedule(principal, rate, months, emi, installments, pay_date, disbursed):
    """Independent re-computation of the first `installments` rows of the amortisation schedule."""
    out, bal = [], principal
    for k in range(1, installments + 1):
        interest = (bal * rate / 12).quantize(D("0.0001"))
        principal_k = emi - interest
        due = add_months(disbursed, k)
        days = (pay_date - due).days
        penalty = (emi * D("0.02") * days / 365).quantize(D("0.0001"))
        out.append((interest, principal_k, penalty, days))
        bal -= principal_k
    return out, bal


def test_scenario_3_two_missed_emis_penalty_interest_principal_and_partial_prepayment(client, wallet_factory, monkeypatch):
    wallet, owner, loan_id, disbursed = _deepa(client, wallet_factory)
    emi = loans.compute_emi(D("200000"), D("0.14"), 24)
    assert emi == D(str(emi)) and abs(emi - D("9603")) < D("1")                     # the spec quotes EMI INR 9,603
    pay_date = add_months(disbursed, 2) + timedelta(days=6)                          # EMIs 1 and 2 are overdue
    monkeypatch.setattr(loans, "today_utc", lambda: pay_date)
    sched, outstanding_before_prepay = _expected_schedule(D("200000"), D("0.14"), 24, emi, 2, pay_date, disbursed)
    penalty = sum(s[2] for s in sched)
    interest = sum(s[0] for s in sched)
    principal = sum(s[1] for s in sched)
    prepay = D("50000")

    before = {c: sys_balance(client, c) for c in ("1020", "4002")}
    wallet_before = balance(client, wallet)
    r = tx(client, owner, "LOAN_EMI_PAYMENT", {"loan_id": loan_id, "account_id": wallet, "pay_overdue": True,
                                               "payment_date": pay_date.isoformat(), "prepayment": "50000"})
    assert r.status_code == 201, r.text
    body = r.json()
    assert_balanced(body)
    lines = {e["narrative"]: D(e["amount"]) for e in body["entries"] if e["entry_type"] == "CREDIT"}
    assert lines["Loan penalty interest income"] == penalty                         # 2% p.a. simple interest on the overdue EMIs
    assert lines["Loan regular interest income"] == interest
    assert lines["Loan principal repaid"] == principal
    assert lines["Loan partial prepayment"] == prepay
    order = [e["narrative"] for e in body["entries"] if e["narrative"].startswith("Loan ") and e["entry_type"] == "CREDIT"]
    assert order.index("Loan penalty interest income") < order.index("Loan regular interest income") < order.index("Loan principal repaid")
    total = penalty + interest + principal + prepay
    assert wallet_before - balance(client, wallet) == total                          # the customer wallet decreases by everything
    assert before["1020"] - sys_balance(client, "1020") == principal + prepay        # loan receivable decreases
    assert sys_balance(client, "4002") - before["4002"] == penalty + interest        # interest + penalty income increase

    outstanding = D("200000") - principal - prepay
    summary = client.get(f"/api/v1/loans/{loan_id}", headers={"X-User-Id": owner}).json()
    assert summary["status"] == "ACTIVE" and summary["installments_paid"] == 2 and summary["remaining_tenure"] == 22
    assert D(summary["outstanding_balance"]) == outstanding.quantize(D("0.0001"))
    assert summary["next_emi_date"] == add_months(disbursed, 3).isoformat()
    assert D(summary["emi"]) == loans.compute_emi(outstanding, D("0.14"), 22) < emi   # revised EMI for the reduced principal
    assert D(summary["original_emi"]) == emi and summary["overdue_installments"] == 0

    # the next ordinary EMI uses the revised EMI and the reduced outstanding principal
    monkeypatch.setattr(loans, "today_utc", lambda: add_months(disbursed, 3))
    nxt = tx(client, owner, "LOAN_EMI_PAYMENT", {"loan_id": loan_id, "account_id": wallet})
    assert nxt.status_code == 201, nxt.text
    i3 = (outstanding * D("0.14") / 12).quantize(D("0.0001"))
    p3 = {e["narrative"]: D(e["amount"]) for e in nxt.json()["entries"] if e["entry_type"] == "CREDIT"}["Loan principal repaid"]
    assert p3 == loans.compute_emi(outstanding, D("0.14"), 22) - i3


def test_scenario_3_validation_and_edge_cases(client, wallet_factory, monkeypatch):
    wallet, owner, loan_id, disbursed = _deepa(client, wallet_factory)
    base = {"loan_id": loan_id, "account_id": wallet, "pay_overdue": True}
    assert err_type(tx(client, owner, "LOAN_EMI_PAYMENT", base)) == "NO_OVERDUE_INSTALLMENTS"        # nothing due yet
    pay_date = add_months(disbursed, 1) + timedelta(days=3)
    monkeypatch.setattr(loans, "today_utc", lambda: pay_date)
    assert err_type(tx(client, owner, "LOAN_EMI_PAYMENT", {**base, "prepayment": "9999999"})) == "PREPAYMENT_EXCEEDS_OUTSTANDING"
    assert tx(client, owner, "LOAN_EMI_PAYMENT", {**base, "prepayment": 5.5}).status_code == 422       # floats are never money
    assert tx(client, owner, "LOAN_EMI_PAYMENT", {**base, "payment_date": (pay_date + timedelta(days=1)).isoformat()}).status_code == 422
    stranger, _ = wallet_factory()
    assert tx(client, owner, "LOAN_EMI_PAYMENT", {**base, "account_id": stranger}).status_code in (403, 422)
    one = tx(client, owner, "LOAN_EMI_PAYMENT", base)                                                    # exactly one overdue EMI
    assert one.status_code == 201
    emi = loans.compute_emi(D("200000"), D("0.14"), 24)
    days = (pay_date - add_months(disbursed, 1)).days
    pen = {e["narrative"]: D(e["amount"]) for e in one.json()["entries"]}["Loan penalty interest income"]
    assert pen == (emi * D("0.02") * days / 365).quantize(D("0.0001"))
    assert tx(client, owner, "LOAN_EMI_PAYMENT", base).status_code == 422                                # already caught up
    key = new_key()
    monkeypatch.setattr(loans, "today_utc", lambda: add_months(disbursed, 2) + timedelta(days=1))
    a = tx(client, owner, "LOAN_EMI_PAYMENT", base, key=key)
    b = tx(client, owner, "LOAN_EMI_PAYMENT", base, key=key)
    assert a.status_code == 201 and b.status_code == 200 and a.json()["journal_id"] == b.json()["journal_id"]   # idempotent


def test_loan_endpoint_visibility(client, wallet_factory):
    wallet, owner, loan_id, _ = _deepa(client, wallet_factory)
    assert client.get(f"/api/v1/loans/{loan_id}", headers={"X-User-Id": owner}).status_code == 200
    assert client.get(f"/api/v1/loans/{loan_id}", headers={"X-User-Id": ADMIN}).status_code == 200
    assert client.get(f"/api/v1/loans/{loan_id}", headers={"X-User-Id": "USER_stranger"}).status_code == 404
    assert client.get(f"/api/v1/loans/{uuid.uuid4()}", headers={"X-User-Id": ADMIN}).status_code == 404
    assert client.get("/api/v1/loans/not-a-uuid", headers={"X-User-Id": ADMIN}).status_code == 404


# ====================================================================== scenario 4: account closure with obligations

def _kiran(client, wallet_factory):
    """INR 12,450 wallet, 2,340 reward points, USD 45.20, a pending merchant refund of INR 3,200."""
    put = put_rate(client, "USD", "INR", "83.00")
    assert put.status_code == 201
    inr, owner = wallet_factory()
    usd, _ = wallet_factory(owner=owner, currency="USD")
    assert post(client, ADMIN, deposit_body(inr, "17550.00")).status_code == 201
    pay = tx(client, owner, "MERCHANT_PAYMENT_QR", qr(inr, amount="5000"))           # 5,000 + 2% fee = 5,100
    assert pay.status_code == 201, pay.text
    assert post(client, ADMIN, {**deposit_body(usd, "45.20"), "payload": {**deposit_body(usd, "45.20")["payload"], "currency": "USD"}}).status_code == 201
    assert grant(client, inr, 2340).status_code == 201
    assert balance(client, inr) == D("12450.0000")
    pend = client.post("/api/v1/pending-refunds", headers={"X-User-Id": ADMIN},
                       json={"account_id": inr, "original_journal_id": pay.json()["journal_id"], "amount": "3200.00",
                             "reason": "merchant refund initiated 2 days ago"})
    assert pend.status_code == 201, pend.text
    return inr, usd, owner, pend.json()


def test_scenario_4_full_closure_walkthrough(client, wallet_factory, monkeypatch):
    monkeypatch.setattr(config, "REFUND_FEE_POLICY", "NONE")                          # the refund returns exactly INR 3,200
    inr, usd, owner, refund = _kiran(client, wallet_factory)
    start = client.post("/api/v1/account-closures", headers={"X-User-Id": owner},
                        json={"bank_reference": "HDFC-0001234", "final_statement_acknowledged": True})
    assert start.status_code == 201, start.text
    cid = start.json()["closure_id"]

    # 1. all new transactions are blocked except those required for closure
    for body in (deposit_body(inr, "10.00"),
                 {"transaction_type": "CUSTOMER_WITHDRAWAL", "payload": {"account_id": inr, "amount": "10.00", "currency": "INR",
                                                                          "beneficiary_verified": True, "beneficiary_reference": "X"}}):
        r = post(client, ADMIN if body["transaction_type"] == "CUSTOMER_DEPOSIT" else owner, body)
        assert r.status_code == 422 and r.json()["error"]["type"] == "ACCOUNT_INVALID"
    assert client.post("/api/v1/account-closures", headers={"X-User-Id": owner},
                       json={"bank_reference": "B", "final_statement_acknowledged": True}).status_code == 422     # one open closure per owner

    # 2. waits for the pending refund
    wait = client.post(f"/api/v1/account-closures/{cid}/advance", headers={"X-User-Id": owner}).json()
    assert wait["status"] == "WAITING_REFUND" and wait["steps"][-1]["step"] == "WAIT_PENDING_REFUND"
    assert balance(client, inr) == D("12450.0000") and balance(client, usd) == D("45.2000")                      # nothing moved yet

    # the refund settles; the closure continues
    assert client.post(f"/api/v1/pending-refunds/{refund['refund_id']}/settle", headers={"X-User-Id": owner}).status_code == 403
    settled = client.post(f"/api/v1/pending-refunds/{refund['refund_id']}/settle", headers={"X-User-Id": ADMIN})
    assert settled.status_code == 200 and settled.json()["status"] == "SETTLED", settled.text
    assert balance(client, inr) == D("15650.0000")                                                               # 12,450 + 3,200

    done = client.post(f"/api/v1/account-closures/{cid}/advance", headers={"X-User-Id": owner})
    assert done.status_code == 200, done.text
    out = done.json()
    assert out["status"] == "COMPLETED"
    steps = {s["step"]: s for s in out["steps"]}
    assert steps["CONVERT_USD"]["status"] == "DONE" and steps["REDEEM_POINTS"]["status"] == "DONE" and steps["SWEEP"]["status"] == "DONE"
    usd_to_inr = (D("45.20") * D("83.00")).quantize(D("0.0001"))
    net_usd = usd_to_inr - (usd_to_inr * config.FX_MARKUP_RATE).quantize(D("0.0001"))
    points_value = D("2340") * D("0.25")
    assert points_value == D("585.0000")
    expected = D("12450") + net_usd + points_value + D("3200")                       # 12,450 + USD conversion + 585 + 3,200
    assert D(out["payout"]["total"]) == expected.quantize(D("0.0001")) and out["payout"]["currency"] == "INR"

    # all of the customer's accounts are zero and CLOSED with a timestamp
    db = SessionLocal()
    try:
        rows = db.execute(text("SELECT id, status, closed_at FROM financial_accounts WHERE id = ANY(:i)"), {"i": [inr, usd]}).all()
        assert all(r[1] == "CLOSED" and r[2] is not None for r in rows)
        assert balance(client, inr) == D("0.0000") and balance(client, usd) == D("0.0000")
        # no further entries: refused by the handlers AND by the database
        assert post(client, ADMIN, deposit_body(inr, "1.00")).status_code == 422
        with pytest.raises(DBAPIError) as e:
            db.execute(text("""INSERT INTO ledger_entries (journal_id, account_id, entry_type, amount, currency, effective_date, created_by,
                               chain_position, idempotency_key, hash)
                               SELECT journal_id, :a, 'DEBIT', 1, 'INR', now(), 'T', 99999999, 'closed-guard', 'x' FROM ledger_entries LIMIT 1"""), {"a": inr})
        assert "CLOSED" in str(e.value)
        db.rollback()
    finally:
        db.close()

    # the final statement covers the whole lifetime and ends at zero; it is reproducible from the immutable ledger
    fs = out["final_statement"]
    inr_w = next(w for w in fs["wallets"] if w["account_id"] == inr)
    assert inr_w["closing_balance"] == "0.0000" and inr_w["entries"] == 7
    regenerated = client.get(f"/api/v1/account-closures/{cid}/statement", headers={"X-User-Id": owner}).json()
    assert regenerated["sha256"] == fs["sha256"]
    types_in_statement = {l["transaction_type"] for w in regenerated["wallets"] for l in w["lines"]}
    assert {"CUSTOMER_DEPOSIT", "MERCHANT_PAYMENT_QR", "REFUND_PARTIAL", "FX_CONVERSION", "REWARD_POINTS_REDEMPTION", "ACCOUNT_CLOSURE_SWEEP"} <= types_in_statement

    # idempotent: advancing again changes nothing; the trial balance still balances
    again = client.post(f"/api/v1/account-closures/{cid}/advance", headers={"X-User-Id": owner}).json()
    assert again["status"] == "COMPLETED" and len(again["steps"]) == len(out["steps"])
    tb = client.get("/api/v1/trial-balance", headers={"X-User-Id": ADMIN}).json()
    assert all(c["balanced"] for c in tb["totals_by_currency"])


def test_scenario_4_merchant_agrees_to_cancel_the_pending_refund(client, wallet_factory):
    inr, usd, owner, refund = _kiran(client, wallet_factory)
    cid = client.post("/api/v1/account-closures", headers={"X-User-Id": ADMIN},
                      json={"owner_reference": owner, "bank_reference": "ICICI-77", "final_statement_acknowledged": True}).json()["closure_id"]
    assert client.post(f"/api/v1/account-closures/{cid}/advance", headers={"X-User-Id": ADMIN}).json()["status"] == "WAITING_REFUND"
    c = client.post(f"/api/v1/pending-refunds/{refund['refund_id']}/cancel", headers={"X-User-Id": ADMIN}, json={"note": "merchant agreed"})
    assert c.status_code == 200 and c.json()["status"] == "CANCELLED"
    assert client.post(f"/api/v1/pending-refunds/{refund['refund_id']}/settle", headers={"X-User-Id": ADMIN}).status_code == 422
    out = client.post(f"/api/v1/account-closures/{cid}/advance", headers={"X-User-Id": ADMIN}).json()
    assert out["status"] == "COMPLETED"
    usd_to_inr = (D("45.20") * D("83.00")).quantize(D("0.0001"))
    expected = D("12450") + usd_to_inr - (usd_to_inr * config.FX_MARKUP_RATE).quantize(D("0.0001")) + D("585")   # no refund
    assert D(out["payout"]["total"]) == expected.quantize(D("0.0001"))


def test_scenario_4_cancelling_a_closure_reactivates_the_wallets_and_authorisation(client, wallet_factory):
    wallet, owner = wallet_factory(balance="500")
    assert client.post("/api/v1/account-closures", headers={"X-User-Id": "USER_other"},
                       json={"owner_reference": owner, "bank_reference": "B", "final_statement_acknowledged": True}).status_code == 403
    assert client.post("/api/v1/account-closures", headers={"X-User-Id": owner},
                       json={"bank_reference": "B", "final_statement_acknowledged": False}).status_code == 422
    cid = client.post("/api/v1/account-closures", headers={"X-User-Id": owner},
                      json={"bank_reference": "B-1", "final_statement_acknowledged": True}).json()["closure_id"]
    assert client.get(f"/api/v1/account-closures/{cid}", headers={"X-User-Id": "USER_other"}).status_code == 404
    assert client.post(f"/api/v1/account-closures/{cid}/cancel", headers={"X-User-Id": owner}).status_code == 403   # admin only
    assert client.post(f"/api/v1/account-closures/{cid}/cancel", headers={"X-User-Id": ADMIN}).json()["status"] == "CANCELLED"
    assert post(client, ADMIN, deposit_body(wallet, "10.00")).status_code == 201                  # active again
    assert client.post(f"/api/v1/account-closures/{cid}/advance", headers={"X-User-Id": owner}).status_code == 422


def test_closing_an_account_with_an_active_loan_is_refused_and_the_state_is_visible(client, wallet_factory):
    wallet, owner, loan_id, _ = _deepa(client, wallet_factory)
    cid = client.post("/api/v1/account-closures", headers={"X-User-Id": owner},
                      json={"bank_reference": "B-2", "final_statement_acknowledged": True}).json()["closure_id"]
    r = client.post(f"/api/v1/account-closures/{cid}/advance", headers={"X-User-Id": owner})
    assert r.status_code == 422 and r.json()["error"]["type"] == "ACTIVE_LOAN_EXISTS"
    assert client.get(f"/api/v1/account-closures/{cid}", headers={"X-User-Id": owner}).json()["status"] == "IN_PROGRESS"
    client.post(f"/api/v1/account-closures/{cid}/cancel", headers={"X-User-Id": ADMIN})
