"""Stage 4: refunds (types 16/17), reversal handler, return-money guards."""

import uuid
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

import pytest

from app import config
from app.database import SessionLocal
from app.errors import ApiError
from app.services.refund_service import RefundError, refund_transaction
from app.services.reversal_service import ReversalError, reverse_transaction
from app.services.transaction_executor import process_transaction
from tests.conftest import new_key
from tests.integration.test_api_transactions import (
    assert_balanced, balance, deposit_body, p2p_body, post,
)
from tests.integration.test_transaction_types import (
    ADMIN, cb, err_type, grant, qr, tx,
)


def pay(client, wallet_factory, balance_="5000", amount="1000"):
    """A QR payment of `amount` with the default 2% customer-paid fee."""
    w, u = wallet_factory(balance=balance_)
    r = tx(client, u, "MERCHANT_PAYMENT_QR", qr(w, amount=amount))
    assert r.status_code == 201
    return w, u, r.json()["journal_id"]


def refund(client, original, amount=None, **kw):
    payload = {"original_journal_id": original, "currency": "INR",
               "reason": "customer return", **kw}
    if amount is None:
        return tx(client, ADMIN, "REFUND_FULL", payload)
    return tx(client, ADMIN, "REFUND_PARTIAL", {**payload, "amount": amount})


# ============================================================ fee policies

@pytest.mark.parametrize("policy,fee_back", [
    ("PROPORTIONAL", "10.0000"),       # 500/1000 of the 20 fee
    ("FULL", "20.0000"),
    ("NONE", "0"),
])
def test_partial_refund_fee_policies(client, wallet_factory, policy, fee_back):
    w, u, original = pay(client, wallet_factory)
    assert balance(client, w) == Decimal("3980.0000")
    r = refund(client, original, "500", fee_policy=policy)
    assert r.status_code == 201
    assert_balanced(r.json())
    assert balance(client, w) == Decimal("3980.0000") + 500 + Decimal(fee_back)


def test_default_policy_comes_from_config(client, wallet_factory, monkeypatch):
    monkeypatch.setattr(config, "REFUND_FEE_POLICY", "NONE")
    w, u, original = pay(client, wallet_factory)
    assert refund(client, original, "500").status_code == 201
    assert balance(client, w) == Decimal("4480.0000")        # no fee back


def test_proportional_policy_returns_exactly_the_fee_in_total(client, wallet_factory):
    w, u, original = pay(client, wallet_factory, amount="100")     # fee 2.00
    for amount in ("33.33", "33.33", "33.34"):
        assert refund(client, original, amount, fee_policy="PROPORTIONAL").status_code == 201
    assert balance(client, w) == Decimal("5000.0000")              # whole 102 back


def test_full_policy_returns_fee_only_once(client, wallet_factory):
    w, u, original = pay(client, wallet_factory)
    assert refund(client, original, "100", fee_policy="FULL").status_code == 201
    assert refund(client, original, "100", fee_policy="FULL").status_code == 201
    assert balance(client, w) == Decimal("3980.0000") + 200 + 20   # fee once


# =============================================================== full refund

def test_full_refund_mirrors_payment_and_fee(client, wallet_factory):
    w, u, original = pay(client, wallet_factory)
    r = refund(client, original)
    assert r.status_code == 201 and len(r.json()["entries"]) == 8
    assert_balanced(r.json())
    assert balance(client, w) == Decimal("5000.0000")
    assert err_type(refund(client, original)) == "ALREADY_REFUNDED"
    assert err_type(refund(client, original, "1")) == "REFUND_EXCEEDS_ORIGINAL"


def test_full_refund_rejected_after_partial(client, wallet_factory):
    w, u, original = pay(client, wallet_factory)
    assert refund(client, original, "100").status_code == 201
    assert err_type(refund(client, original)) == "ALREADY_REFUNDED"


# ======================================================= anti-fraud / rules

def test_total_refunds_never_exceed_original(client, wallet_factory):
    w, u, original = pay(client, wallet_factory)
    assert refund(client, original, "600").status_code == 201
    over = refund(client, original, "401")
    assert err_type(over) == "REFUND_EXCEEDS_ORIGINAL"
    assert over.json()["error"]["details"]["remaining"] == "400.0000"
    assert refund(client, original, "400").status_code == 201
    assert err_type(refund(client, original, "0.0001")) == "REFUND_EXCEEDS_ORIGINAL"


def test_refund_rules(client, wallet_factory, monkeypatch):
    w, u, original = pay(client, wallet_factory)
    payload = {"original_journal_id": original, "currency": "INR",
               "reason": "x", "amount": "10"}
    assert tx(client, u, "REFUND_PARTIAL", payload).status_code == 403
    assert tx(client, ADMIN, "REFUND_PARTIAL",
              {**payload, "original_journal_id": str(uuid.uuid4())}).status_code == 404
    deposit = post(client, u, deposit_body(w, "10")).json()["journal_id"]
    assert err_type(refund(client, deposit, "5")) == "INVALID_ORIGINAL"
    assert tx(client, ADMIN, "REFUND_PARTIAL", {**payload, "currency": "USD"}).status_code == 422
    assert tx(client, ADMIN, "REFUND_PARTIAL", {**payload, "amount": 5.5}).status_code == 422
    assert tx(client, ADMIN, "REFUND_PARTIAL", {**payload, "reason": ""}).status_code == 422
    monkeypatch.setattr(config, "REFUND_WINDOW_DAYS", -1)
    assert err_type(refund(client, original, "5")) == "REFUND_WINDOW_EXPIRED"


def test_refund_is_a_corrective_journal_not_a_credit(client, wallet_factory):
    """Incident card 8: the refund references the original journal."""
    w, u, original = pay(client, wallet_factory)
    body = refund(client, original, "100").json()
    assert body["transaction_type"] == "REFUND_PARTIAL"
    from sqlalchemy import text
    db = SessionLocal()
    try:
        ref = db.execute(text("SELECT reference_id FROM journal_transactions "
                              "WHERE journal_id = :j"), {"j": body["journal_id"]}).scalar_one()
        assert str(ref) == original
    finally:
        db.close()


def test_refund_idempotent_retry(client, wallet_factory):
    w, u, original = pay(client, wallet_factory)
    key = new_key()
    payload = {"original_journal_id": original, "currency": "INR",
               "reason": "x", "amount": "100"}
    a = tx(client, ADMIN, "REFUND_PARTIAL", payload, key)
    b = tx(client, ADMIN, "REFUND_PARTIAL", payload, key)
    assert a.status_code == 201 and b.status_code == 200 and a.json() == b.json()
    assert balance(client, w) == Decimal("3980.0000") + 100 + 2


# ================================================================== P2P

def test_p2p_refund_with_fee(client, wallet_factory, monkeypatch):
    monkeypatch.setattr(config, "P2P_FEE_RATE", Decimal("0.01"))
    a, ua = wallet_factory(balance="1000")
    b, _ = wallet_factory()
    original = post(client, ua, p2p_body(a, b, "400")).json()["journal_id"]
    assert balance(client, a) == Decimal("596.0000") and balance(client, b) == 400
    r = refund(client, original, "100", fee_policy="PROPORTIONAL")
    assert r.status_code == 201
    assert_balanced(r.json())
    assert balance(client, a) == Decimal("697.0000")         # +100 +1 fee share
    assert balance(client, b) == Decimal("300.0000")


def test_p2p_refund_fails_when_recipient_spent_funds(client, wallet_factory):
    a, ua = wallet_factory(balance="1000")
    b, ub = wallet_factory()
    original = post(client, ua, p2p_body(a, b, "400")).json()["journal_id"]
    from tests.integration.test_api_transactions import withdraw_body
    assert post(client, ub, withdraw_body(b, "350")).status_code == 201
    r = refund(client, original, "100")
    assert err_type(r) == "INSUFFICIENT_BALANCE"
    assert balance(client, a) == Decimal("600.0000")


# ============================================ shared cap across return paths

def test_chargeback_and_refund_share_one_cap(client, wallet_factory):
    w, u, original = pay(client, wallet_factory)
    assert tx(client, ADMIN, "CHARGEBACK", cb(original, "600")).status_code == 201
    assert err_type(refund(client, original, "500")) == "REFUND_EXCEEDS_ORIGINAL"
    assert refund(client, original, "400").status_code == 201
    assert err_type(tx(client, ADMIN, "CHARGEBACK", cb(original, "1"))) == "CHARGEBACK_EXCEEDS_ORIGINAL"


def test_legacy_refund_service_respects_new_refunds(client, wallet_factory):
    a, ua = wallet_factory(balance="1000")
    b, _ = wallet_factory()
    original = post(client, ua, p2p_body(a, b, "400")).json()["journal_id"]
    assert refund(client, original, "300").status_code == 201
    db = SessionLocal()
    try:
        with pytest.raises(RefundError):
            refund_transaction(db, uuid.UUID(original), "200", new_key(), "ADMIN:x")
    finally:
        db.close()


# ================================================================ reversal

def test_reversal_handler_via_api(client, wallet_factory):
    w, u, original = pay(client, wallet_factory)
    key = new_key()
    h = {"X-User-Id": ADMIN, "X-Idempotency-Key": key}
    r = client.post(f"/api/v1/transactions/{original}/reversal",
                    json={"reason": "merchant error"}, headers=h)
    assert r.status_code == 201
    assert_balanced(r.json())
    assert balance(client, w) == Decimal("5000.0000")
    again = client.post(f"/api/v1/transactions/{original}/reversal",
                        json={"reason": "merchant error"}, headers=h)
    assert again.status_code == 200 and again.json() == r.json()
    second = client.post(f"/api/v1/transactions/{original}/reversal",
                         json={"reason": "again"},
                         headers={**h, "X-Idempotency-Key": new_key()})
    assert second.status_code == 422 and err_type(second) == "ALREADY_REVERSED"


def test_reversal_rules(client, wallet_factory):
    w, u, original = pay(client, wallet_factory)
    h = lambda user: {"X-User-Id": user, "X-Idempotency-Key": new_key()}
    assert client.post(f"/api/v1/transactions/{original}/reversal",
                       json={"reason": "x"}, headers=h(u)).status_code == 403
    assert client.post(f"/api/v1/transactions/{uuid.uuid4()}/reversal",
                       json={"reason": "x"}, headers=h(ADMIN)).status_code == 404
    assert client.post(f"/api/v1/transactions/{original}/reversal",
                       json={}, headers=h(ADMIN)).status_code == 422


def test_reversal_refused_after_refund_and_vice_versa(client, wallet_factory):
    w, u, original = pay(client, wallet_factory)
    assert refund(client, original, "100").status_code == 201
    r = client.post(f"/api/v1/transactions/{original}/reversal",
                    json={"reason": "x"},
                    headers={"X-User-Id": ADMIN, "X-Idempotency-Key": new_key()})
    assert err_type(r) == "ALREADY_PARTIALLY_RETURNED"
    db = SessionLocal()                      # the legacy service agrees
    try:
        with pytest.raises(ReversalError):
            reverse_transaction(db, uuid.UUID(original), new_key(), ADMIN, "x")
    finally:
        db.close()

    w2, u2, original2 = pay(client, wallet_factory)
    assert client.post(f"/api/v1/transactions/{original2}/reversal",
                       json={"reason": "x"},
                       headers={"X-User-Id": ADMIN,
                                "X-Idempotency-Key": new_key()}).status_code == 201
    assert err_type(refund(client, original2, "10")) == "ALREADY_REVERSED"
    assert err_type(tx(client, ADMIN, "CHARGEBACK", cb(original2))) == "ALREADY_REVERSED"


def test_reversing_a_redemption_restores_points(client, wallet_factory):
    w, u = wallet_factory()
    grant(client, w, 1000)
    red = tx(client, u, "REWARD_POINTS_REDEMPTION", {"account_id": w, "points": 400})
    journal = red.json()["journal_id"]
    r = client.post(f"/api/v1/transactions/{journal}/reversal", json={"reason": "undo"},
                    headers={"X-User-Id": ADMIN, "X-Idempotency-Key": new_key()})
    assert r.status_code == 201, r.json()
    from app.services.transactions.campaigns import points_balance
    db = SessionLocal()
    try:
        assert points_balance(db, w) == 1000
    finally:
        db.close()


def test_reversed_refund_reopens_the_refundable_amount(client, wallet_factory):
    w, u, original = pay(client, wallet_factory)
    first = refund(client, original, "1000").json()["journal_id"]
    assert err_type(refund(client, original, "1")) == "REFUND_EXCEEDS_ORIGINAL"
    assert client.post(f"/api/v1/transactions/{first}/reversal", json={"reason": "oops"},
                       headers={"X-User-Id": ADMIN,
                                "X-Idempotency-Key": new_key()}).status_code == 201
    assert refund(client, original, "1000").status_code == 201


# ============================================================== concurrency

def test_concurrent_double_refund_results_in_exactly_one(client, wallet_factory):
    w, u, original = pay(client, wallet_factory)
    body = {"transaction_type": "REFUND_FULL",
            "payload": {"original_journal_id": original, "currency": "INR",
                        "reason": "race"}}

    def call(_):
        try:
            return process_transaction(ADMIN, new_key(), body)
        except ApiError as exc:
            return exc

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(call, range(8)))
    assert sum(not isinstance(r, ApiError) for r in results) == 1
    assert balance(client, w) == Decimal("5000.0000")


def test_concurrent_partial_refunds_never_exceed_original(client, wallet_factory):
    w, u, original = pay(client, wallet_factory)

    def call(_):
        try:
            return process_transaction(ADMIN, new_key(), {
                "transaction_type": "REFUND_PARTIAL",
                "payload": {"original_journal_id": original, "currency": "INR",
                            "reason": "race", "amount": "200",
                            "fee_policy": "PROPORTIONAL"}})
        except ApiError as exc:
            return exc

    with ThreadPoolExecutor(max_workers=10) as pool:
        results = list(pool.map(call, range(10)))
    assert sum(not isinstance(r, ApiError) for r in results) == 5
    assert balance(client, w) == Decimal("5000.0000")      # exactly everything back


def test_concurrent_refund_and_reversal_cannot_both_win(client, wallet_factory):
    w, u, original = pay(client, wallet_factory)

    def refunder(_):
        return process_transaction(ADMIN, new_key(), {
            "transaction_type": "REFUND_FULL",
            "payload": {"original_journal_id": original, "currency": "INR",
                        "reason": "race"}})

    def reverser(_):
        return process_transaction(ADMIN, new_key(), {
            "transaction_type": "REVERSAL",
            "payload": {"original_journal_id": original, "reason": "race"}})

    def call(i):
        try:
            return (refunder if i % 2 else reverser)(i)
        except ApiError as exc:
            return exc

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(call, range(8)))
    assert sum(not isinstance(r, ApiError) for r in results) == 1
    assert balance(client, w) == Decimal("5000.0000")


def test_concurrent_legacy_reversal_and_refund_handler(client, wallet_factory):
    w, u, original = pay(client, wallet_factory)

    def legacy(_):
        db = SessionLocal()
        try:
            return reverse_transaction(db, uuid.UUID(original), new_key(), ADMIN, "race")
        except Exception as exc:
            return exc
        finally:
            db.close()

    def handler(_):
        try:
            return process_transaction(ADMIN, new_key(), {
                "transaction_type": "REFUND_FULL",
                "payload": {"original_journal_id": original, "currency": "INR",
                            "reason": "race"}})
        except ApiError as exc:
            return exc

    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(legacy if i % 2 else handler, i) for i in range(8)]
        results = [f.result() for f in futures]
    winners = [r for r in results if not isinstance(r, Exception)]
    assert len(winners) == 1, results
    assert balance(client, w) == Decimal("5000.0000")
