"""Scenario builders shared by the P1 per-type matrix and the randomised run.

Every builder reuses payload shapes and expected amounts that the existing,
passing suite already asserts (see the cited tests), so no accounting rule is
re-interpreted here. Tests only: nothing in this module changes application
behaviour, schema or data outside the throw-away wallets/campaigns/billers that
each call creates in the test database.

Environment assumptions (same as the existing suite): the seeded reference data (merchants such as
MERCH-GROCERY-01 / MERCH-GAMBLING, the chart of accounts, SYS-2001 liability accounts), default configuration
(no NOVAPAY_* overrides of fees, limits or NOVAPAY_REFUND_FEE_POLICY=PROPORTIONAL), and a database that
has been migrated and seeded. Dates use UTC because the application does.

Contract
--------
ok_<type>(env, rng=None)   -> (user, body, check)
    `check(response_json)` makes exact assertions when rng is None (fixed
    amounts); with an rng, amounts vary deterministically and `check` only
    asserts what holds for every amount (balanced entries).
bad_<type>(env)            -> (user, body, expected_status, watch)
    `watch` maps wallet_id -> balance that must be unchanged afterwards.
edge_<type>(env)           -> None (asserts internally)
"""

import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

from sqlalchemy import text

from src.database import SessionLocal
from tests.conftest import new_key
from tests.integration.test_api_transactions import (
    assert_balanced, balance, card_body, deposit_body, p2p_body, post,
    withdraw_body,
)
from tests.integration.test_fx import convert, put_rate
from tests.integration.test_refunds import pay, refund
from tests.integration.test_transaction_types import (
    ADMIN, accrual, bill, cb, closure, disburse, err_type, grant,
    make_biller, make_campaign, online, payout, qr, tx,
)

__all__ = ["make_env", "utc_today", "BUILDERS", "ledger_entry_count", "post_body"]


def utc_today() -> date:
    """The application validates dates against UTC; date.today() is local time and
    is wrong for a few hours a day on a machine ahead of UTC (observed on this host)."""
    return datetime.now(timezone.utc).date()


def make_env(client, wallet_factory):
    return SimpleNamespace(client=client, wf=wallet_factory, rate_ready=False)


def ledger_entry_count() -> int:
    db = SessionLocal()
    try:
        return db.execute(text("SELECT count(*) FROM ledger_entries")).scalar_one()
    finally:
        db.close()


def post_body(env, user, body, key=None):
    return post(env.client, user, body, key)


def _bal(e, wallet):
    return balance(e.client, wallet)


def _amount(rng, fixed, lo, hi):
    """Fixed amount for exact tests; seeded random 2-dp amount otherwise."""
    if rng is None:
        return fixed
    return format(Decimal(rng.randint(lo * 100, hi * 100)) / 100, ".2f")


def _body(kind, payload):
    return {"transaction_type": kind, "payload": payload}


def _ensure_rate(e):
    if not e.rate_ready:
        r = put_rate(e.client, "USD", "INR", "83.42")
        assert r.status_code == 201, r.text
        e.rate_ready = True


def _loan(e, extra="10000"):
    w, u = e.wf()
    r = tx(e.client, ADMIN, "LOAN_DISBURSEMENT", disburse(w))
    assert r.status_code == 201, r.text
    assert post(e.client, ADMIN, deposit_body(w, extra)).status_code == 201
    return w, u, r.json()["journal_id"]


# ------------------------------------------------------------ 1 deposit
def ok_deposit(e, rng=None):
    a = _amount(rng, "1000.00", 10, 5000)
    w, u = e.wf()

    def check(r):
        assert len(r["entries"]) == 2
        assert_balanced(r)
        if rng is None:
            assert _bal(e, w) == Decimal(a)
    return u, deposit_body(w, a), check


def bad_deposit(e):
    w, u = e.wf()
    return u, deposit_body(w, "10.12345"), 422, {w: Decimal("0")}


def edge_deposit(e):
    w, u = e.wf()
    key = new_key()
    first = post(e.client, u, deposit_body(w, "250"), key)
    again = post(e.client, u, deposit_body(w, "250"), key)
    assert first.status_code == 201 and again.status_code == 200
    assert again.json() == first.json()
    assert _bal(e, w) == Decimal("250.0000")        # credited once


# ------------------------------------------------------- 2 card deposit
def ok_deposit_card(e, rng=None):
    a = _amount(rng, "1000", 100, 4000)
    w, u = e.wf()

    def check(r):
        assert len(r["entries"]) == 4
        assert_balanced(r)
        if rng is None:
            assert _bal(e, w) == Decimal("1000.0000")
    return u, card_body(w, a), check


def bad_deposit_card(e):
    w, u = e.wf()
    return u, card_body(w, gateway_response_code="05"), 422, {w: Decimal("0")}


def edge_deposit_card(e):
    w, u = e.wf()
    r = post(e.client, u, card_body(w, fee="0"))
    assert r.status_code == 201 and len(r.json()["entries"]) == 2
    assert_balanced(r.json())
    assert _bal(e, w) == Decimal("1000.0000")


# ----------------------------------------------------------- 3 withdrawal
def ok_withdrawal(e, rng=None):
    a = _amount(rng, "300", 1, 900)
    w, u = e.wf(balance="1000")

    def check(r):
        assert_balanced(r)
        if rng is None:
            assert _bal(e, w) == Decimal("700.0000")
    return u, withdraw_body(w, a), check


def bad_withdrawal(e):
    w, u = e.wf(balance="100")
    return u, withdraw_body(w, "250"), 422, {w: Decimal("100.0000")}


def edge_withdrawal(e):
    w, u = e.wf(balance="100")
    assert post(e.client, u, withdraw_body(w, "100")).status_code == 201
    assert _bal(e, w) == Decimal("0.0000")                # exact balance allowed
    r = post(e.client, u, withdraw_body(w, "0.01"))
    assert r.status_code == 422 and err_type(r) == "INSUFFICIENT_BALANCE"
    assert _bal(e, w) == Decimal("0.0000")                # never negative


# ----------------------------------------------------------------- 4 P2P
def ok_p2p(e, rng=None):
    a = _amount(rng, "400", 1, 900)
    s, u = e.wf(balance="1000")
    r_, _ = e.wf()

    def check(r):
        assert len(r["entries"]) == 2
        assert_balanced(r)
        if rng is None:
            assert _bal(e, s) == Decimal("600.0000")
            assert _bal(e, r_) == Decimal("400.0000")
    return u, p2p_body(s, r_, a), check


def bad_p2p(e):
    s, u = e.wf(balance="1000")
    return u, p2p_body(s, s), 422, {s: Decimal("1000.0000")}


def edge_p2p(e):
    s, u = e.wf(balance="1000")
    r_, _ = e.wf()
    assert post(e.client, u, p2p_body(s, r_, "1000")).status_code == 201
    assert _bal(e, s) == Decimal("0.0000") and _bal(e, r_) == Decimal("1000.0000")
    over = post(e.client, u, p2p_body(s, r_, "0.01"))
    assert over.status_code == 422 and err_type(over) == "INSUFFICIENT_BALANCE"


# ----------------------------------------------------------- 5 merchant QR
def ok_qr(e, rng=None):
    a = _amount(rng, "1000", 10, 2000)
    w, u = e.wf(balance="10000")

    def check(r):
        assert len(r["entries"]) == 8
        assert_balanced(r)
        if rng is None:
            assert _bal(e, w) == Decimal("8980.0000")      # 1000 + 2% fee
    return u, _body("MERCHANT_PAYMENT_QR", qr(w, amount=a)), check


def bad_qr(e):
    w, u = e.wf(balance="5000")
    return (u, _body("MERCHANT_PAYMENT_QR", qr(w, "MERCH-GAMBLING")), 422,
            {w: Decimal("5000.0000")})


def edge_qr(e):
    w, u = e.wf(balance="1000")
    r = tx(e.client, u, "MERCHANT_PAYMENT_QR", qr(w, amount="1000"))
    assert r.status_code == 422 and err_type(r) == "INSUFFICIENT_BALANCE"   # fee counts
    w2, u2 = e.wf(balance="1020")
    assert tx(e.client, u2, "MERCHANT_PAYMENT_QR", qr(w2, amount="1000")).status_code == 201
    assert _bal(e, w2) == Decimal("0.0000")                                  # exact boundary


# --------------------------------------------------------- 6 merchant online
def ok_online(e, rng=None):
    w, u = e.wf(balance="5000")

    def check(r):
        assert len(r["entries"]) == 10
        assert_balanced(r)
        assert _bal(e, w) == Decimal("3980.0000")
    return (u, _body("MERCHANT_PAYMENT_ONLINE",
                     online(w, gateway_fee="15",
                            acquirer_reference_number="1" * 23)), check)


def bad_online(e):
    w, u = e.wf(balance="5000")
    expired = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    return (u, _body("MERCHANT_PAYMENT_ONLINE", online(w, session_expires_at=expired)),
            422, {w: Decimal("5000.0000")})


def edge_online(e):
    w, u = e.wf(balance="5000")
    r = tx(e.client, u, "MERCHANT_PAYMENT_ONLINE",
           online(w, acquirer_reference_number="123"))
    assert r.status_code == 422                              # ARN must be 23 digits
    r = tx(e.client, u, "MERCHANT_PAYMENT_ONLINE", online(w, gateway_fee="1000"))
    assert r.status_code == 422                              # fee larger than allowed
    assert _bal(e, w) == Decimal("5000.0000")


# ------------------------------------------------------------ 7 bill payment
def ok_bill(e, rng=None):
    a = _amount(rng, "500", 50, 800)
    biller = make_biller(fee="5")
    w, u = e.wf(balance="1000")

    def check(r):
        assert len(r["entries"]) == 8
        assert_balanced(r)
        if rng is None:
            assert _bal(e, w) == Decimal("495.0000")        # 500 + 5 fee
    return u, _body("BILL_PAYMENT", bill(w, biller, amount=a)), check


def bad_bill(e):
    w, u = e.wf(balance="1000")
    return (u, _body("BILL_PAYMENT", bill(w, "NO-SUCH-BILLER")), 404,
            {w: Decimal("1000.0000")})


def edge_bill(e):
    biller = make_biller()
    w, u = e.wf(balance="1000")
    paid = bill(w, biller, ref=f"SAME-{uuid.uuid4().hex[:8]}")
    assert tx(e.client, u, "BILL_PAYMENT", paid).status_code == 201
    again = tx(e.client, u, "BILL_PAYMENT", paid)
    assert err_type(again) == "BILL_ALREADY_PAID"
    assert _bal(e, w) == Decimal("500.0000")                 # charged once


# --------------------------------------------------------- 8 interest accrual
def ok_accrual(e, rng=None):
    w, _ = e.wf(balance="10000")

    def check(r):
        assert_balanced(r)
        amounts = {x["entry_type"]: x["amount"] for x in r["entries"]}
        assert amounts == {"DEBIT": "1.0959", "CREDIT": "1.0959"}   # 10000*4%/365
    return ADMIN, _body("INTEREST_ACCRUAL", accrual(w, utc_today())), check


def bad_accrual(e):
    w, _ = e.wf(balance="10000")
    future = accrual(w, utc_today() + timedelta(days=1))
    return ADMIN, _body("INTEREST_ACCRUAL", future), 422, {w: Decimal("10000.0000")}


def edge_accrual(e):
    w, _ = e.wf(balance="10000")
    assert tx(e.client, ADMIN, "INTEREST_ACCRUAL", accrual(w, utc_today())).status_code == 201
    assert err_type(tx(e.client, ADMIN, "INTEREST_ACCRUAL", accrual(w, utc_today()))) == "ALREADY_ACCRUED"
    low, _ = e.wf(balance="500")
    assert err_type(tx(e.client, ADMIN, "INTEREST_ACCRUAL", accrual(low, utc_today()))) == "BELOW_MINIMUM_BALANCE"


# ---------------------------------------------------------- 9 interest payout
def ok_payout(e, rng=None):
    w, _ = e.wf(balance="10000")
    assert tx(e.client, ADMIN, "INTEREST_ACCRUAL", accrual(w, utc_today())).status_code == 201

    def check(r):
        assert_balanced(r)
        assert r["entries"][0]["amount"] == "1.0959"                  # gross
        assert _bal(e, w) == Decimal("10000.9863")                    # net of 10% TDS
    return ADMIN, _body("INTEREST_PAYOUT", payout(w, pan="ABCDE1234F")), check


def bad_payout(e):
    w, _ = e.wf(balance="10000")
    assert tx(e.client, ADMIN, "INTEREST_ACCRUAL", accrual(w, utc_today())).status_code == 201
    return (ADMIN, _body("INTEREST_PAYOUT", payout(w, pan="bad")), 422,
            {w: Decimal("10000.0000")})


def edge_payout(e):
    w, _ = e.wf(balance="10000")
    assert err_type(tx(e.client, ADMIN, "INTEREST_PAYOUT", payout(w))) == "NOTHING_TO_PAY"
    assert tx(e.client, ADMIN, "INTEREST_ACCRUAL", accrual(w, utc_today())).status_code == 201
    assert tx(e.client, ADMIN, "INTEREST_PAYOUT", payout(w)).status_code == 201
    assert _bal(e, w) == Decimal("10000.8767")                        # no PAN: 20% TDS


# ------------------------------------------------------ 10 monthly maintenance fee
def ok_fee(e, rng=None):
    w, _ = e.wf(balance="500")

    def check(r):
        assert len(r["entries"]) == 4
        assert_balanced(r)
        assert _bal(e, w) == Decimal("450.0000")
    return (ADMIN, _body("MONTHLY_MAINTENANCE_FEE",
                         {"account_id": w, "billing_month": "2025-01"}), check)


def bad_fee(e):
    w, _ = e.wf(balance="500")
    return (ADMIN, _body("MONTHLY_MAINTENANCE_FEE",
                         {"account_id": w, "billing_month": "2025-13"}), 422,
            {w: Decimal("500.0000")})


def edge_fee(e):
    w, _ = e.wf(balance="500")
    body = {"account_id": w, "billing_month": "2025-02"}
    assert tx(e.client, ADMIN, "MONTHLY_MAINTENANCE_FEE", body).status_code == 201
    assert err_type(tx(e.client, ADMIN, "MONTHLY_MAINTENANCE_FEE", body)) == "ALREADY_BILLED"
    assert _bal(e, w) == Decimal("450.0000")                          # billed once


# ----------------------------------------------------------- 11 cashback
def ok_cashback(e, rng=None):
    code = make_campaign("CASHBACK", per_user_cap="500")
    w, _ = e.wf()

    def check(r):
        assert len(r["entries"]) == 4
        assert_balanced(r)
        assert _bal(e, w) == Decimal("300.0000")
    return (ADMIN, _body("CASHBACK_CREDIT",
                         {"account_id": w, "campaign_code": code, "amount": "300",
                          "currency": "INR"}), check)


def bad_cashback(e):
    code = make_campaign("CASHBACK", status="PAUSED")
    w, _ = e.wf()
    return (ADMIN, _body("CASHBACK_CREDIT",
                         {"account_id": w, "campaign_code": code, "amount": "10",
                          "currency": "INR"}), 422, {w: Decimal("0")})


def edge_cashback(e):
    code = make_campaign("CASHBACK", per_user_cap="500")
    w, _ = e.wf()

    def body(a):
        return {"account_id": w, "campaign_code": code, "amount": a, "currency": "INR"}
    assert tx(e.client, ADMIN, "CASHBACK_CREDIT", body("300")).status_code == 201
    assert err_type(tx(e.client, ADMIN, "CASHBACK_CREDIT", body("300"))) == "CAP_EXCEEDED"
    assert tx(e.client, ADMIN, "CASHBACK_CREDIT", body("200")).status_code == 201   # exactly the cap
    assert _bal(e, w) == Decimal("500.0000")


# ------------------------------------------------------------- 12 promo
def ok_promo(e, rng=None):
    code = make_campaign("PROMO", fixed_amount="75")
    w, u = e.wf()

    def check(r):
        assert_balanced(r)
        assert _bal(e, w) == Decimal("75.0000")
    return (u, _body("PROMOTIONAL_CREDIT",
                     {"account_id": w, "promo_code": code, "currency": "INR"}), check)


def bad_promo(e):
    w, u = e.wf()
    return (u, _body("PROMOTIONAL_CREDIT",
                     {"account_id": w, "promo_code": "NO-SUCH-PROMO",
                      "currency": "INR"}), 404, {w: Decimal("0")})


def edge_promo(e):
    code = make_campaign("PROMO", fixed_amount="75")
    w, u = e.wf()
    body = {"account_id": w, "promo_code": code, "currency": "INR"}
    assert tx(e.client, u, "PROMOTIONAL_CREDIT", body).status_code == 201
    assert err_type(tx(e.client, u, "PROMOTIONAL_CREDIT", body)) == "PROMO_ALREADY_USED"
    assert _bal(e, w) == Decimal("75.0000")


# --------------------------------------------------- 13 loan disbursement
def ok_disbursement(e, rng=None):
    w, _ = e.wf()

    def check(r):
        assert len(r["entries"]) == 5
        assert_balanced(r)
        assert _bal(e, w) == Decimal("99000.0000")       # 100,000 less 1% fee
    return ADMIN, _body("LOAN_DISBURSEMENT", disburse(w)), check


def bad_disbursement(e):
    w, _ = e.wf()
    return (ADMIN, _body("LOAN_DISBURSEMENT", disburse(w, credit_score=600)), 422,
            {w: Decimal("0")})


def edge_disbursement(e):
    w, _ = e.wf()
    assert tx(e.client, ADMIN, "LOAN_DISBURSEMENT", disburse(w)).status_code == 201
    assert err_type(tx(e.client, ADMIN, "LOAN_DISBURSEMENT", disburse(w))) == "ACTIVE_LOAN_EXISTS"
    assert _bal(e, w) == Decimal("99000.0000")                       # one loan only


# ------------------------------------------------------- 14 loan EMI payment
def ok_emi(e, rng=None):
    w, u, loan_id = _loan(e)

    def check(r):
        assert_balanced(r)
        credits = {x["narrative"]: x["amount"] for x in r["entries"]
                   if x["entry_type"] == "CREDIT"}
        assert credits["Loan interest and penalty income"] == "1000.0000"
        assert credits["Loan principal repaid"] == "7884.8789"
    return u, _body("LOAN_EMI_PAYMENT", {"loan_id": loan_id, "account_id": w}), check


def bad_emi(e):
    w, u, loan_id = _loan(e)
    return ("stranger", _body("LOAN_EMI_PAYMENT", {"loan_id": loan_id, "account_id": w}),
            403, {w: Decimal("109000.0000")})


def edge_emi(e):
    w, u, loan_id = _loan(e, "50000")
    too_much = tx(e.client, u, "LOAN_EMI_PAYMENT",
                  {"loan_id": loan_id, "account_id": w, "prepayment": "999999"})
    assert err_type(too_much) == "PREPAYMENT_EXCEEDS_OUTSTANDING"
    ok = tx(e.client, u, "LOAN_EMI_PAYMENT",
            {"loan_id": loan_id, "account_id": w, "prepayment": "20000"})
    assert ok.status_code == 201
    assert_balanced(ok.json())


# ------------------------------------------------------------ 15 FX conversion
def ok_fx(e, rng=None):
    _ensure_rate(e)
    usd, u = e.wf(currency="USD", balance="100")
    inr, _ = e.wf(owner=u)

    def check(r):
        assert_balanced(r)
        assert _bal(e, usd) == Decimal("0.0000")
        assert _bal(e, inr) == Decimal("8300.2900")      # 100 * 83.42 less 0.5% markup
    return (u, _body("FX_CONVERSION",
                     {"source_account_id": usd, "target_account_id": inr,
                      "amount": "100", "purpose_code": "TRAVEL"}), check)


def bad_fx(e):
    _ensure_rate(e)
    a, u = e.wf(balance="100")
    b, _ = e.wf(owner=u)
    return (u, _body("FX_CONVERSION",
                     {"source_account_id": a, "target_account_id": b,
                      "amount": "10", "purpose_code": "TRAVEL"}), 422,
            {a: Decimal("100.0000"), b: Decimal("0")})          # same currency pair


def edge_fx(e):
    _ensure_rate(e)
    usd, u = e.wf(currency="USD", balance="10")
    inr, _ = e.wf(owner=u)
    r = convert(e.client, u, usd, inr, "20")
    assert r.status_code == 422 and err_type(r) == "INSUFFICIENT_BALANCE"
    assert _bal(e, usd) == Decimal("10.0000") and _bal(e, inr) == Decimal("0.0000")
    other, ou = e.wf(currency="USD", balance="10")
    inr2, _ = e.wf(owner=ou)
    assert convert(e.client, "stranger", other, inr2, "5").status_code == 403


# --------------------------------------------------------------- 16 full refund
def ok_refund_full(e, rng=None):
    w, u, original = pay(e.client, e.wf)

    def check(r):
        assert_balanced(r)
        assert _bal(e, w) == Decimal("5000.0000")        # principal and fee returned
    return (ADMIN, _body("REFUND_FULL",
                         {"original_journal_id": original, "currency": "INR",
                          "reason": "customer return"}), check)


def bad_refund_full(e):
    return (ADMIN, _body("REFUND_FULL",
                         {"original_journal_id": str(uuid.uuid4()), "currency": "INR",
                          "reason": "customer return"}), 404, {})


def edge_refund_full(e):
    w, u, original = pay(e.client, e.wf)
    assert refund(e.client, original, "500").status_code == 201
    second = refund(e.client, original)                     # full after partial
    assert second.status_code == 422
    assert _bal(e, w) == Decimal("4490.0000")               # 3980 + 500 + 10 proportional fee


# ------------------------------------------------------------ 17 partial refund
def ok_refund_partial(e, rng=None):
    w, u, original = pay(e.client, e.wf)

    def check(r):
        assert_balanced(r)
        assert _bal(e, w) == Decimal("4490.0000")        # 3980 + 500 + 10 (PROPORTIONAL)
    return (ADMIN, _body("REFUND_PARTIAL",
                         {"original_journal_id": original, "currency": "INR",
                          "reason": "customer return", "amount": "500"}), check)


def bad_refund_partial(e):
    w, u, original = pay(e.client, e.wf)
    return (ADMIN, _body("REFUND_PARTIAL",
                         {"original_journal_id": original, "currency": "INR",
                          "reason": "customer return", "amount": "1500"}), 422,
            {w: Decimal("3980.0000")})


def edge_refund_partial(e):
    w, u, original = pay(e.client, e.wf)
    assert refund(e.client, original, "500").status_code == 201
    assert refund(e.client, original, "500").status_code == 201
    assert refund(e.client, original, "1").status_code == 422   # cap reached
    assert _bal(e, w) == Decimal("5000.0000")                   # fee returned exactly once in total


# ----------------------------------------------------------------- 18 chargeback
def ok_chargeback(e, rng=None):
    w, u, original = pay(e.client, e.wf)

    def check(r):
        assert_balanced(r)
        assert _bal(e, w) == Decimal("4388.0000")        # 3980 + 400 + 8 fee share
    return ADMIN, _body("CHARGEBACK", cb(original, "400")), check


def bad_chargeback(e):
    w, u, original = pay(e.client, e.wf)
    return u, _body("CHARGEBACK", cb(original)), 403, {w: Decimal("3980.0000")}


def edge_chargeback(e):
    w, u, original = pay(e.client, e.wf)
    assert tx(e.client, ADMIN, "CHARGEBACK", cb(original, "400")).status_code == 201
    assert tx(e.client, ADMIN, "CHARGEBACK", cb(original, "600")).status_code == 201
    over = tx(e.client, ADMIN, "CHARGEBACK", cb(original, "1"))
    assert err_type(over) == "CHARGEBACK_EXCEEDS_ORIGINAL"
    assert _bal(e, w) == Decimal("5000.0000")


# --------------------------------------------------- 19 reward points redemption
def ok_redemption(e, rng=None):
    w, u = e.wf()
    assert grant(e.client, w, 1000).status_code == 201

    def check(r):
        assert_balanced(r)
        assert _bal(e, w) == Decimal("100.0000")          # 400 pts * 0.25
    return u, _body("REWARD_POINTS_REDEMPTION", {"account_id": w, "points": 400}), check


def bad_redemption(e):
    w, u = e.wf()
    assert grant(e.client, w, 500).status_code == 201
    return (u, _body("REWARD_POINTS_REDEMPTION", {"account_id": w, "points": 0}), 422,
            {w: Decimal("0")})


def edge_redemption(e):
    w, u = e.wf()
    assert grant(e.client, w, 500).status_code == 201
    below = tx(e.client, u, "REWARD_POINTS_REDEMPTION", {"account_id": w, "points": 50})
    assert err_type(below) == "BELOW_MINIMUM_REDEMPTION"
    assert tx(e.client, u, "REWARD_POINTS_REDEMPTION",
              {"account_id": w, "points": 500}).status_code == 201     # all points
    more = tx(e.client, u, "REWARD_POINTS_REDEMPTION", {"account_id": w, "points": 100})
    assert err_type(more) == "INSUFFICIENT_POINTS"


# ------------------------------------------------------------- 20 closure sweep
def ok_closure(e, rng=None):
    w, u = e.wf(balance="1234.56")

    def check(r):
        assert len(r["entries"]) == 2
        assert_balanced(r)
        assert _bal(e, w) == Decimal("0.0000")
        status = e.client.get(f"/api/v1/accounts/{w}/balance",
                              headers={"X-User-Id": "ADMIN_test_reader"}).json()["status"]
        assert status == "CLOSED"
    return u, _body("ACCOUNT_CLOSURE_SWEEP", closure(w)), check


def bad_closure(e):
    w, u = e.wf(balance="20000")
    return (u, _body("ACCOUNT_CLOSURE_SWEEP",
                     closure(w, final_statement_acknowledged=False)), 422,
            {w: Decimal("20000.0000")})


def edge_closure(e):
    empty, eu = e.wf()
    r = tx(e.client, eu, "ACCOUNT_CLOSURE_SWEEP", closure(empty))
    assert err_type(r) == "NOTHING_TO_SWEEP"
    w, u = e.wf(balance="100")
    assert tx(e.client, u, "ACCOUNT_CLOSURE_SWEEP", closure(w)).status_code == 201
    after = post(e.client, u, deposit_body(w, "10"))
    assert after.status_code == 422                      # closed account takes no entries


# (number, transaction_type, ok, bad, edge)
BUILDERS = [
    (1, "CUSTOMER_DEPOSIT", ok_deposit, bad_deposit, edge_deposit),
    (2, "CUSTOMER_DEPOSIT_CARD", ok_deposit_card, bad_deposit_card, edge_deposit_card),
    (3, "CUSTOMER_WITHDRAWAL", ok_withdrawal, bad_withdrawal, edge_withdrawal),
    (4, "P2P_TRANSFER", ok_p2p, bad_p2p, edge_p2p),
    (5, "MERCHANT_PAYMENT_QR", ok_qr, bad_qr, edge_qr),
    (6, "MERCHANT_PAYMENT_ONLINE", ok_online, bad_online, edge_online),
    (7, "BILL_PAYMENT", ok_bill, bad_bill, edge_bill),
    (8, "INTEREST_ACCRUAL", ok_accrual, bad_accrual, edge_accrual),
    (9, "INTEREST_PAYOUT", ok_payout, bad_payout, edge_payout),
    (10, "MONTHLY_MAINTENANCE_FEE", ok_fee, bad_fee, edge_fee),
    (11, "CASHBACK_CREDIT", ok_cashback, bad_cashback, edge_cashback),
    (12, "PROMOTIONAL_CREDIT", ok_promo, bad_promo, edge_promo),
    (13, "LOAN_DISBURSEMENT", ok_disbursement, bad_disbursement, edge_disbursement),
    (14, "LOAN_EMI_PAYMENT", ok_emi, bad_emi, edge_emi),
    (15, "FX_CONVERSION", ok_fx, bad_fx, edge_fx),
    (16, "REFUND_FULL", ok_refund_full, bad_refund_full, edge_refund_full),
    (17, "REFUND_PARTIAL", ok_refund_partial, bad_refund_partial, edge_refund_partial),
    (18, "CHARGEBACK", ok_chargeback, bad_chargeback, edge_chargeback),
    (19, "REWARD_POINTS_REDEMPTION", ok_redemption, bad_redemption, edge_redemption),
    (20, "ACCOUNT_CLOSURE_SWEEP", ok_closure, bad_closure, edge_closure),
]
