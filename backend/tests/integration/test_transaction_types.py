"""Stage 3: transaction types 5-14 and 18-21."""

import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import text

from app import config
from app.database import SessionLocal
from app.errors import ApiError
from app.services.reversal_service import reverse_transaction
from app.services.transaction_executor import process_transaction
from app.services.transactions import loans
from tests.conftest import new_key
from tests.integration.test_api_transactions import (
    assert_balanced, balance, deposit_body, post,
)

ADMIN = "ADMIN:ops"


def tx(client, user, tx_type, payload, key=None):
    return post(client, user, {"transaction_type": tx_type, "payload": payload}, key)


def err_type(r):
    return r.json()["error"]["type"]


def qr(account, merchant="MERCH-GROCERY-01", amount="1000", **kw):
    return {"account_id": account, "merchant_id": merchant, "amount": amount,
            "currency": "INR", **kw}


def online(account, **kw):
    base = qr(account)
    base.update({
        "session_id": "sess-1",
        "session_expires_at": (datetime.now(timezone.utc)
                               + timedelta(minutes=10)).isoformat(),
    })
    base.update(kw)
    return base


def sql(statement, **params):
    db = SessionLocal()
    try:
        db.execute(text(statement), params)
        db.commit()
    finally:
        db.close()


def make_campaign(kind, **over):
    code = f"T-{uuid.uuid4().hex[:10]}"
    f = {"code": code, "kind": kind, "status": "ACTIVE",
         "starts_at": datetime.now(timezone.utc) - timedelta(days=1),
         "ends_at": datetime.now(timezone.utc) + timedelta(days=1),
         "fixed_amount": None, "per_user_cap": None, "campaign_cap": None}
    f.update(over)
    sql("""INSERT INTO campaigns (code, kind, status, starts_at, ends_at,
                                  fixed_amount, per_user_cap, campaign_cap)
           VALUES (:code,:kind,:status,:starts_at,:ends_at,:fixed_amount,
                   :per_user_cap,:campaign_cap)""", **f)
    return code


def make_biller(fee="0", status="ACTIVE"):
    bid = f"B-{uuid.uuid4().hex[:10]}"
    sql("INSERT INTO billers (biller_id,name,status,convenience_fee) "
        "VALUES (:b,'Test biller',:s,:f)", b=bid, s=status, f=fee)
    return bid


def run_concurrently(fn, count, workers=6):
    def call(i):
        try:
            return fn(i)
        except ApiError as exc:
            return exc

    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(call, range(count)))
    return [r for r in results if not isinstance(r, ApiError)]


# ===================================================== 5 merchant QR

def test_qr_payment_fee_and_balanced(client, wallet_factory):
    w, u = wallet_factory(balance="10000")
    r = tx(client, u, "MERCHANT_PAYMENT_QR", qr(w))
    assert r.status_code == 201
    body = r.json()
    assert len(body["entries"]) == 8          # 4 principal + 4 fee
    assert_balanced(body)
    assert balance(client, w) == Decimal("8980.0000")   # 1000 + 2% fee


def test_qr_payment_with_tax(client, wallet_factory, monkeypatch):
    monkeypatch.setattr(config, "MERCHANT_TCS_RATE", Decimal("0.01"))
    w, u = wallet_factory(balance="10000")
    r = tx(client, u, "MERCHANT_PAYMENT_QR", qr(w))
    assert r.status_code == 201 and len(r.json()["entries"]) == 12
    assert_balanced(r.json())
    assert balance(client, w) == Decimal("8970.0000")   # 1000 + 20 fee + 10 TCS


@pytest.mark.parametrize("merchant,status,etype", [
    ("MERCH-SUSPENDED", 422, "MERCHANT_INACTIVE"),
    ("MERCH-GAMBLING", 422, "MCC_NOT_PERMITTED"),
    ("MERCH-NOPE", 404, "MERCHANT_NOT_FOUND"),
])
def test_qr_merchant_rules(client, wallet_factory, merchant, status, etype):
    w, u = wallet_factory(balance="5000")
    r = tx(client, u, "MERCHANT_PAYMENT_QR", qr(w, merchant))
    assert r.status_code == status and err_type(r) == etype
    assert balance(client, w) == Decimal("5000.0000")


def test_qr_fee_counts_toward_balance_and_ownership(client, wallet_factory):
    w, u = wallet_factory(balance="1000")
    r = tx(client, u, "MERCHANT_PAYMENT_QR", qr(w, amount="1000"))  # needs 1020
    assert r.status_code == 422 and err_type(r) == "INSUFFICIENT_BALANCE"
    assert r.json()["error"]["details"]["requested_amount"] == "1020.0000"
    assert tx(client, "stranger", "MERCHANT_PAYMENT_QR",
              qr(w, amount="10")).status_code == 403


# ===================================================== 6 merchant online

def test_online_payment_with_gateway_fee(client, wallet_factory):
    w, u = wallet_factory(balance="5000")
    r = tx(client, u, "MERCHANT_PAYMENT_ONLINE",
           online(w, gateway_fee="15", acquirer_reference_number="1" * 23))
    assert r.status_code == 201 and len(r.json()["entries"]) == 10
    assert_balanced(r.json())
    assert balance(client, w) == Decimal("3980.0000")


@pytest.mark.parametrize("override", [
    {"session_expires_at": (datetime.now(timezone.utc)
                            - timedelta(minutes=1)).isoformat()},
    {"session_expires_at": "2099-01-01T00:00:00"},      # no timezone
    {"gateway_fee": "1000"},
    {"acquirer_reference_number": "123"},
])
def test_online_payment_rejections(client, wallet_factory, override):
    w, u = wallet_factory(balance="5000")
    r = tx(client, u, "MERCHANT_PAYMENT_ONLINE", online(w, **override))
    assert r.status_code == 422
    assert balance(client, w) == Decimal("5000.0000")


# ===================================================== 7 bill payment

def bill(account, biller, ref=None, amount="500", due=None):
    return {"account_id": account, "biller_id": biller,
            "bill_reference": ref or f"REF-{uuid.uuid4().hex[:8]}",
            "amount": amount, "currency": "INR",
            "due_date": (due or date.today() + timedelta(days=5)).isoformat()}


def test_bill_payment_with_convenience_fee(client, wallet_factory):
    biller = make_biller(fee="5")
    w, u = wallet_factory(balance="1000")
    r = tx(client, u, "BILL_PAYMENT", bill(w, biller))
    assert r.status_code == 201 and len(r.json()["entries"]) == 8
    assert_balanced(r.json())
    assert balance(client, w) == Decimal("495.0000")


def test_bill_rejections(client, wallet_factory):
    w, u = wallet_factory(balance="1000")
    closed = make_biller(status="CLOSED")
    ok = make_biller()
    assert err_type(tx(client, u, "BILL_PAYMENT", bill(w, closed))) == "BILLER_INACTIVE"
    assert err_type(tx(client, u, "BILL_PAYMENT", bill(w, "NOPE"))) == "BILLER_NOT_FOUND"
    overdue = bill(w, ok, due=date.today() - timedelta(days=1))
    assert err_type(tx(client, u, "BILL_PAYMENT", overdue)) == "BILL_OVERDUE"
    paid = bill(w, ok, ref="SAME-BILL")
    assert tx(client, u, "BILL_PAYMENT", paid).status_code == 201
    assert err_type(tx(client, u, "BILL_PAYMENT", paid)) == "BILL_ALREADY_PAID"


def test_bill_cannot_be_paid_twice_concurrently(wallet_factory):
    ok = make_biller()
    wallets = [wallet_factory(balance="1000") for _ in range(6)]
    ref = f"RACE-{uuid.uuid4().hex[:6]}"

    def call(i):
        w, u = wallets[i]
        return process_transaction(
            u, new_key(),
            {"transaction_type": "BILL_PAYMENT", "payload": bill(w, ok, ref=ref)})

    assert len(run_concurrently(call, 6)) == 1


# ===================================================== 8 interest accrual

def accrual(account, d=None):
    return {"account_id": account, "accrual_date": (d or date.today()).isoformat()}


def test_interest_accrual_act365(client, wallet_factory):
    w, _ = wallet_factory(balance="10000")
    r = tx(client, ADMIN, "INTEREST_ACCRUAL", accrual(w))
    assert r.status_code == 201
    body = r.json()
    assert_balanced(body)
    amounts = {e["entry_type"]: e["amount"] for e in body["entries"]}
    assert amounts == {"DEBIT": "1.0959", "CREDIT": "1.0959"}   # 10000*4%/365


def test_interest_accrual_rules(client, wallet_factory):
    low, _ = wallet_factory(balance="500")
    w, _ = wallet_factory(balance="5000")
    assert err_type(tx(client, ADMIN, "INTEREST_ACCRUAL", accrual(low))) == "BELOW_MINIMUM_BALANCE"
    assert tx(client, ADMIN, "INTEREST_ACCRUAL", accrual(w)).status_code == 201
    assert err_type(tx(client, ADMIN, "INTEREST_ACCRUAL", accrual(w))) == "ALREADY_ACCRUED"
    future = accrual(w, date.today() + timedelta(days=1))
    assert tx(client, ADMIN, "INTEREST_ACCRUAL", future).status_code == 422


# ===================================================== 9 interest payout

def payout(account, period="2025-06", **kw):
    return {"account_id": account, "period": period, **kw}


def test_interest_payout_with_tds(client, wallet_factory):
    w, _ = wallet_factory(balance="10000")
    tx(client, ADMIN, "INTEREST_ACCRUAL", accrual(w))
    r = tx(client, ADMIN, "INTEREST_PAYOUT", payout(w, pan="ABCDE1234F"))
    assert r.status_code == 201
    assert_balanced(r.json())
    assert r.json()["entries"][0]["amount"] == "1.0959"         # gross
    assert balance(client, w) == Decimal("10000.9863")          # net of 10% TDS 0.1096


def test_interest_payout_without_pan_uses_higher_tds(client, wallet_factory):
    w, _ = wallet_factory(balance="10000")
    tx(client, ADMIN, "INTEREST_ACCRUAL", accrual(w))
    assert tx(client, ADMIN, "INTEREST_PAYOUT", payout(w)).status_code == 201
    assert balance(client, w) == Decimal("10000.8767")          # 20% TDS 0.2192


def test_interest_payout_rules(client, wallet_factory):
    w, _ = wallet_factory(balance="10000")
    assert err_type(tx(client, ADMIN, "INTEREST_PAYOUT", payout(w))) == "NOTHING_TO_PAY"
    tx(client, ADMIN, "INTEREST_ACCRUAL", accrual(w))
    assert tx(client, ADMIN, "INTEREST_PAYOUT", payout(w, pan="bad")).status_code == 422
    assert err_type(tx(client, ADMIN, "INTEREST_PAYOUT",
                       payout(w, expected_amount="9.99"))) == "ACCRUED_AMOUNT_MISMATCH"
    assert tx(client, ADMIN, "INTEREST_PAYOUT", payout(w, "2025-07")).status_code == 201
    assert err_type(tx(client, ADMIN, "INTEREST_PAYOUT", payout(w, "2025-07"))) in (
        "NOTHING_TO_PAY", "ALREADY_PAID")


# ===================================================== 10 monthly fee

def test_monthly_fee_charged(client, wallet_factory):
    w, _ = wallet_factory(balance="500")
    r = tx(client, ADMIN, "MONTHLY_MAINTENANCE_FEE",
           {"account_id": w, "billing_month": "2025-01"})
    assert r.status_code == 201 and len(r.json()["entries"]) == 4
    assert_balanced(r.json())
    assert balance(client, w) == Decimal("450.0000")


def test_monthly_fee_rules(client, wallet_factory):
    rich, _ = wallet_factory(balance="20000")
    poor, _ = wallet_factory(balance="10")
    month = date.today().strftime("%Y-%m")
    assert err_type(tx(client, ADMIN, "MONTHLY_MAINTENANCE_FEE",
                       {"account_id": rich, "billing_month": month})) == "FEE_WAIVED"
    r = tx(client, ADMIN, "MONTHLY_MAINTENANCE_FEE",
           {"account_id": poor, "billing_month": "2025-01"})
    assert err_type(r) == "INSUFFICIENT_BALANCE"
    assert tx(client, ADMIN, "MONTHLY_MAINTENANCE_FEE",
              {"account_id": poor, "billing_month": "2025-13"}).status_code == 422


def test_monthly_fee_billed_once_per_month(client, wallet_factory):
    w, _ = wallet_factory(balance="500")
    body = {"account_id": w, "billing_month": "2025-02"}
    assert tx(client, ADMIN, "MONTHLY_MAINTENANCE_FEE", body).status_code == 201
    assert err_type(tx(client, ADMIN, "MONTHLY_MAINTENANCE_FEE", body)) == "ALREADY_BILLED"


# ===================================================== 11 cashback

def test_cashback_credit_and_caps(client, wallet_factory):
    code = make_campaign("CASHBACK", per_user_cap="500")
    w, _ = wallet_factory()

    def cb_(amt):
        return {"account_id": w, "campaign_code": code, "amount": amt,
                "currency": "INR"}

    r = tx(client, ADMIN, "CASHBACK_CREDIT", cb_("300"))
    assert r.status_code == 201 and len(r.json()["entries"]) == 4
    assert_balanced(r.json())
    assert balance(client, w) == Decimal("300.0000")
    assert err_type(tx(client, ADMIN, "CASHBACK_CREDIT", cb_("300"))) == "CAP_EXCEEDED"
    assert tx(client, ADMIN, "CASHBACK_CREDIT", cb_("200")).status_code == 201


def test_cashback_campaign_budget_cap(client, wallet_factory):
    code = make_campaign("CASHBACK", campaign_cap="250")
    a, _ = wallet_factory()
    b, _ = wallet_factory()

    def body(w, amt):
        return {"account_id": w, "campaign_code": code, "amount": amt,
                "currency": "INR"}

    assert tx(client, ADMIN, "CASHBACK_CREDIT", body(a, "200")).status_code == 201
    assert err_type(tx(client, ADMIN, "CASHBACK_CREDIT", body(b, "100"))) == "CAP_EXCEEDED"


def test_cashback_rejections(client, wallet_factory):
    w, u = wallet_factory()
    paused = make_campaign("CASHBACK", status="PAUSED")
    expired = make_campaign(
        "CASHBACK", starts_at=datetime.now(timezone.utc) - timedelta(days=3),
        ends_at=datetime.now(timezone.utc) - timedelta(days=1))

    def body(code):
        return {"account_id": w, "campaign_code": code, "amount": "10",
                "currency": "INR"}

    assert err_type(tx(client, ADMIN, "CASHBACK_CREDIT", body(paused))) == "CAMPAIGN_NOT_ACTIVE"
    assert err_type(tx(client, ADMIN, "CASHBACK_CREDIT", body(expired))) == "CAMPAIGN_NOT_ACTIVE"
    assert tx(client, ADMIN, "CASHBACK_CREDIT", body("NOPE")).status_code == 404
    assert tx(client, u, "CASHBACK_CREDIT", body(paused)).status_code == 403


# ===================================================== 12 promo

def test_promo_credit_one_time_use(client, wallet_factory):
    code = make_campaign("PROMO", fixed_amount="75")
    w, u = wallet_factory()
    body = {"account_id": w, "promo_code": code, "currency": "INR"}
    r = tx(client, u, "PROMOTIONAL_CREDIT", body)
    assert r.status_code == 201
    assert_balanced(r.json())
    assert balance(client, w) == Decimal("75.0000")
    assert err_type(tx(client, u, "PROMOTIONAL_CREDIT", body)) == "PROMO_ALREADY_USED"
    other, ou = wallet_factory()
    assert tx(client, ou, "PROMOTIONAL_CREDIT",
              {**body, "account_id": other}).status_code == 201


def test_promo_rejections(client, wallet_factory):
    w, u = wallet_factory()
    expired = make_campaign(
        "PROMO", fixed_amount="10",
        starts_at=datetime.now(timezone.utc) - timedelta(days=3),
        ends_at=datetime.now(timezone.utc) - timedelta(days=1))
    assert err_type(tx(client, u, "PROMOTIONAL_CREDIT",
                       {"account_id": w, "promo_code": expired,
                        "currency": "INR"})) == "CAMPAIGN_NOT_ACTIVE"
    assert tx(client, u, "PROMOTIONAL_CREDIT",
              {"account_id": w, "promo_code": "NOPE", "currency": "INR"}).status_code == 404
    cashback = make_campaign("CASHBACK")
    assert tx(client, u, "PROMOTIONAL_CREDIT",
              {"account_id": w, "promo_code": cashback,
               "currency": "INR"}).status_code == 404


def test_promo_cannot_be_redeemed_twice_concurrently(wallet_factory):
    code = make_campaign("PROMO", fixed_amount="50")
    w, u = wallet_factory()
    body = {"transaction_type": "PROMOTIONAL_CREDIT",
            "payload": {"account_id": w, "promo_code": code, "currency": "INR"}}
    assert len(run_concurrently(
        lambda i: process_transaction(u, new_key(), body), 6)) == 1


# ===================================================== 13 / 14 loans

def disburse(account, **kw):
    base = {"account_id": account, "principal": "100000", "currency": "INR",
            "annual_rate": "0.12", "tenor_months": 12, "credit_score": 750,
            "sanction_letter_ref": f"SL-{uuid.uuid4().hex[:6]}"}
    base.update(kw)
    return base


def test_loan_disbursement_entries(client, wallet_factory):
    w, _ = wallet_factory()
    r = tx(client, ADMIN, "LOAN_DISBURSEMENT", disburse(w))
    assert r.status_code == 201
    body = r.json()
    assert len(body["entries"]) == 5
    assert_balanced(body)
    assert balance(client, w) == Decimal("99000.0000")    # 100,000 less 1% fee
    db = SessionLocal()
    try:
        state = loans.loan_state(db, uuid.UUID(body["journal_id"]))
    finally:
        db.close()
    assert state["outstanding"] == Decimal("100000.0000")
    assert state["emi"] == loans.compute_emi(
        Decimal("100000"), Decimal("0.12"), 12)


def test_emi_formula_known_values():
    assert loans.compute_emi(Decimal("100000"), Decimal("0.12"), 12) == Decimal("8884.8789")
    assert loans.compute_emi(Decimal("1200"), Decimal("0"), 12) == Decimal("100.0000")


def test_loan_disbursement_rules(client, wallet_factory):
    w, _ = wallet_factory()
    assert err_type(tx(client, ADMIN, "LOAN_DISBURSEMENT",
                       disburse(w, credit_score=600))) == "CREDIT_SCORE_TOO_LOW"
    assert err_type(tx(client, ADMIN, "LOAN_DISBURSEMENT",
                       disburse(w, principal="5000000"))) == "LIMIT_EXCEEDED"
    assert tx(client, ADMIN, "LOAN_DISBURSEMENT",
              disburse(w, annual_rate=0.12)).status_code == 422         # float
    assert tx(client, ADMIN, "LOAN_DISBURSEMENT",
              disburse(w, sanction_letter_ref="")).status_code == 422
    assert tx(client, ADMIN, "LOAN_DISBURSEMENT", disburse(w)).status_code == 201
    assert err_type(tx(client, ADMIN, "LOAN_DISBURSEMENT", disburse(w))) == "ACTIVE_LOAN_EXISTS"


def _loan(client, wallet_factory, extra_funds="10000"):
    w, u = wallet_factory()
    r = tx(client, ADMIN, "LOAN_DISBURSEMENT", disburse(w))
    assert r.status_code == 201
    post(client, ADMIN, deposit_body(w, extra_funds))
    return w, u, r.json()["journal_id"]


def test_emi_split_and_full_repayment(client, wallet_factory):
    w, u, loan_id = _loan(client, wallet_factory, "10000")
    first = tx(client, u, "LOAN_EMI_PAYMENT", {"loan_id": loan_id, "account_id": w})
    assert first.status_code == 201
    assert_balanced(first.json())
    amounts = {e["narrative"]: e["amount"] for e in first.json()["entries"]
               if e["entry_type"] == "CREDIT"}
    assert amounts["Loan interest and penalty income"] == "1000.0000"
    assert amounts["Loan principal repaid"] == "7884.8789"

    for _ in range(11):                       # remaining installments
        post(client, ADMIN, deposit_body(w, "9000"))
        r = tx(client, u, "LOAN_EMI_PAYMENT", {"loan_id": loan_id, "account_id": w})
        assert r.status_code == 201, r.json()

    db = SessionLocal()
    try:
        assert loans.loan_state(db, uuid.UUID(loan_id))["outstanding"] == 0
    finally:
        db.close()
    assert err_type(tx(client, u, "LOAN_EMI_PAYMENT",
                       {"loan_id": loan_id, "account_id": w})) == "LOAN_CLOSED"


def test_emi_late_penalty_and_prepayment(client, wallet_factory, monkeypatch):
    w, u, loan_id = _loan(client, wallet_factory, "50000")
    monkeypatch.setattr(loans, "today_utc", lambda: date.today() + timedelta(days=45))
    r = tx(client, u, "LOAN_EMI_PAYMENT", {"loan_id": loan_id, "account_id": w})
    assert r.status_code == 201
    income = next(e for e in r.json()["entries"]
                  if e["narrative"] == "Loan interest and penalty income")
    # 1000 interest + 2% of the 8884.8789 EMI as late penalty (177.6976)
    assert income["amount"] == "1177.6976"
    monkeypatch.undo()

    pre = tx(client, u, "LOAN_EMI_PAYMENT",
             {"loan_id": loan_id, "account_id": w, "prepayment": "20000"})
    assert pre.status_code == 201
    too_much = tx(client, u, "LOAN_EMI_PAYMENT",
                  {"loan_id": loan_id, "account_id": w, "prepayment": "999999"})
    assert err_type(too_much) == "PREPAYMENT_EXCEEDS_OUTSTANDING"


def test_emi_rejections(client, wallet_factory):
    w, u, loan_id = _loan(client, wallet_factory)
    other, ou = wallet_factory(balance="1000")
    assert err_type(tx(client, ou, "LOAN_EMI_PAYMENT",
                       {"loan_id": loan_id, "account_id": other})) == "ACCOUNT_INVALID"
    assert tx(client, u, "LOAN_EMI_PAYMENT",
              {"loan_id": str(uuid.uuid4()), "account_id": w}).status_code == 404
    assert tx(client, "stranger", "LOAN_EMI_PAYMENT",
              {"loan_id": loan_id, "account_id": w}).status_code == 403
    assert tx(client, u, "LOAN_EMI_PAYMENT",
              {"loan_id": loan_id, "account_id": w, "prepayment": 5.5}).status_code == 422


# ===================================================== 18 chargeback

def cb(original, amount="400", **kw):
    return {"original_journal_id": original, "amount": amount, "currency": "INR",
            "dispute_code": "4837", "evidence_reference": "EVID-1",
            "arn": "7" * 23, **kw}


def test_chargeback_partial_with_proportional_fee(client, wallet_factory):
    w, u = wallet_factory(balance="5000")
    original = tx(client, u, "MERCHANT_PAYMENT_QR", qr(w)).json()["journal_id"]
    assert balance(client, w) == Decimal("3980.0000")
    r = tx(client, ADMIN, "CHARGEBACK", cb(original, "400"))
    assert r.status_code == 201
    assert_balanced(r.json())
    assert balance(client, w) == Decimal("4388.0000")      # +400 principal +8 fee share
    assert tx(client, ADMIN, "CHARGEBACK", cb(original, "600")).status_code == 201
    over = tx(client, ADMIN, "CHARGEBACK", cb(original, "1"))
    assert err_type(over) == "CHARGEBACK_EXCEEDS_ORIGINAL"
    assert balance(client, w) == Decimal("5000.0000")      # fully returned incl. fee


def test_chargeback_with_merchant_fee(client, wallet_factory, monkeypatch):
    monkeypatch.setattr(config, "CHARGEBACK_FEE", Decimal("25"))
    w, u = wallet_factory(balance="5000")
    original = tx(client, u, "MERCHANT_PAYMENT_QR", qr(w)).json()["journal_id"]
    r = tx(client, ADMIN, "CHARGEBACK", cb(original))
    assert r.status_code == 201 and len(r.json()["entries"]) == 10
    assert_balanced(r.json())


def test_chargeback_rejections(client, wallet_factory):
    w, u = wallet_factory(balance="5000")
    original = tx(client, u, "MERCHANT_PAYMENT_ONLINE",
                  online(w, acquirer_reference_number="1" * 23)).json()["journal_id"]
    assert tx(client, u, "CHARGEBACK", cb(original)).status_code == 403
    assert err_type(tx(client, ADMIN, "CHARGEBACK", cb(original))) == "ARN_MISMATCH"
    assert tx(client, ADMIN, "CHARGEBACK", cb(original, arn="1" * 23)).status_code == 201
    assert tx(client, ADMIN, "CHARGEBACK", cb(str(uuid.uuid4()))).status_code == 404
    assert tx(client, ADMIN, "CHARGEBACK", cb(original, dispute_code="")).status_code == 422
    deposit = post(client, u, deposit_body(w, "100")).json()["journal_id"]
    assert err_type(tx(client, ADMIN, "CHARGEBACK", cb(deposit))) == "INVALID_ORIGINAL"


def test_chargeback_after_reversal_rejected(client, wallet_factory):
    w, u = wallet_factory(balance="5000")
    original = tx(client, u, "MERCHANT_PAYMENT_QR", qr(w)).json()["journal_id"]
    db = SessionLocal()
    try:
        reverse_transaction(db, uuid.UUID(original), new_key(), "ADMIN:ops", "test")
    finally:
        db.close()
    assert err_type(tx(client, ADMIN, "CHARGEBACK", cb(original))) == "ALREADY_REVERSED"


# ===================================================== 19 / 21 rewards

def grant(client, w, points):
    return tx(client, ADMIN, "REWARD_POINTS_GRANT",
              {"account_id": w, "points": points, "reason": "test"})


def test_reward_redemption(client, wallet_factory):
    w, u = wallet_factory()
    g = grant(client, w, 1000)
    assert g.status_code == 201 and len(g.json()["entries"]) == 2
    r = tx(client, u, "REWARD_POINTS_REDEMPTION", {"account_id": w, "points": 400})
    assert r.status_code == 201
    assert_balanced(r.json())
    assert balance(client, w) == Decimal("100.0000")        # 400 pts * 0.25
    assert err_type(tx(client, u, "REWARD_POINTS_REDEMPTION",
                       {"account_id": w, "points": 700})) == "INSUFFICIENT_POINTS"


def test_reward_rules(client, wallet_factory):
    w, u = wallet_factory()
    grant(client, w, 500)
    assert err_type(tx(client, u, "REWARD_POINTS_REDEMPTION",
                       {"account_id": w, "points": 50})) == "BELOW_MINIMUM_REDEMPTION"
    assert tx(client, "stranger", "REWARD_POINTS_REDEMPTION",
              {"account_id": w, "points": 100}).status_code == 403
    assert tx(client, u, "REWARD_POINTS_GRANT",
              {"account_id": w, "points": 10, "reason": "x"}).status_code == 403
    assert tx(client, u, "REWARD_POINTS_REDEMPTION",
              {"account_id": w, "points": 0}).status_code == 422


def test_points_cannot_be_double_redeemed(wallet_factory, client):
    w, u = wallet_factory()
    grant(client, w, 1000)
    body = {"transaction_type": "REWARD_POINTS_REDEMPTION",
            "payload": {"account_id": w, "points": 600}}
    assert len(run_concurrently(
        lambda i: process_transaction(u, new_key(), body), 6)) == 1
    db = SessionLocal()
    try:
        assert db.execute(text("SELECT SUM(points) FROM reward_points_ledger "
                               "WHERE account_id=:a"), {"a": w}).scalar_one() == 400
    finally:
        db.close()


# ===================================================== 20 closure

def closure(account, **kw):
    return {"account_id": account, "currency": "INR", "beneficiary_verified": True,
            "beneficiary_reference": "ACC-9", "final_statement_acknowledged": True,
            **kw}


def test_account_closure_sweeps_and_closes(client, wallet_factory):
    w, u = wallet_factory(balance="1234.56")
    r = tx(client, u, "ACCOUNT_CLOSURE_SWEEP", closure(w))
    assert r.status_code == 201 and len(r.json()["entries"]) == 2
    assert_balanced(r.json())
    assert balance(client, w) == 0
    assert client.get(f"/api/v1/accounts/{w}/balance", headers={"X-User-Id": "ADMIN_test_reader"}).json()["status"] == "CLOSED"
    assert post(client, u, deposit_body(w, "10")).status_code == 422     # no longer active


def test_closure_blockers(client, wallet_factory):
    w, u = wallet_factory(balance="20000")
    assert err_type(tx(client, u, "ACCOUNT_CLOSURE_SWEEP",
                       closure(w, final_statement_acknowledged=False))) == "COMPLIANCE_REJECTED"
    assert tx(client, "stranger", "ACCOUNT_CLOSURE_SWEEP", closure(w)).status_code == 403
    tx(client, ADMIN, "INTEREST_ACCRUAL", accrual(w))
    assert err_type(tx(client, u, "ACCOUNT_CLOSURE_SWEEP", closure(w))) == "PENDING_SETTLEMENT"
    tx(client, ADMIN, "INTEREST_PAYOUT", payout(w, "2025-08"))
    assert tx(client, u, "ACCOUNT_CLOSURE_SWEEP", closure(w)).status_code == 201


def test_closure_blocked_by_active_loan_and_empty_wallet(client, wallet_factory):
    w, u, _ = _loan(client, wallet_factory)
    assert err_type(tx(client, u, "ACCOUNT_CLOSURE_SWEEP", closure(w))) == "ACTIVE_LOAN_EXISTS"
    empty, eu = wallet_factory()
    assert err_type(tx(client, eu, "ACCOUNT_CLOSURE_SWEEP", closure(empty))) == "NOTHING_TO_SWEEP"


def test_closure_is_idempotent(client, wallet_factory):
    w, u = wallet_factory(balance="100")
    key = new_key()
    a = tx(client, u, "ACCOUNT_CLOSURE_SWEEP", closure(w), key)
    b = tx(client, u, "ACCOUNT_CLOSURE_SWEEP", closure(w), key)
    assert a.status_code == 201 and b.status_code == 200
    assert a.json() == b.json()


# ===================================================== global invariants

def test_system_invariants_after_all_types(client):
    """Every posted journal balances, the trial balance balances per currency,
    snapshots reconcile, and the customer-liability account equals the sum of
    all customer wallets (the ADR-006 invariant)."""

    from app.services.trial_balance_service import (
        generate_trial_balance, reconcile_snapshots)

    db = SessionLocal()
    try:
        tb = generate_trial_balance(db)
        assert tb["balanced"] is True
        assert reconcile_snapshots(db)["status"] == "OK"

        unbalanced = db.execute(text("""
            SELECT journal_id FROM ledger_entries
            GROUP BY journal_id, currency
            HAVING SUM(CASE WHEN entry_type='DEBIT' THEN amount ELSE -amount END) <> 0
        """)).all()
        assert unbalanced == []

        liability = db.execute(text("""
            SELECT COALESCE(SUM(CASE WHEN l.entry_type='CREDIT' THEN l.amount
                                     ELSE -l.amount END), 0)
            FROM ledger_entries l JOIN financial_accounts a ON a.id = l.account_id
            WHERE a.account_number = 'SYS-2001'""")).scalar_one()
        wallets = db.execute(text("""
            SELECT COALESCE(SUM(CASE WHEN l.entry_type='DEBIT' THEN l.amount
                                     ELSE -l.amount END), 0)
            FROM ledger_entries l JOIN financial_accounts a ON a.id = l.account_id
            JOIN account_catalog c ON c.id = a.catalog_id
            WHERE c.account_code = '1001' AND a.currency = 'INR'
              AND a.owner_reference <> 'NOVAPAY_SYSTEM'""")).scalar_one()
        print("2001 liability:", liability, " customer wallets:", wallets)
        assert liability == wallets
    finally:
        db.close()
