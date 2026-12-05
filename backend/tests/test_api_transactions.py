"""Stage 1: API, handler registry, types 1-4, errors, idempotency."""

import uuid
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

import pytest
from sqlalchemy import text

from app import config
from app.database import SessionLocal
from app.errors import ApiError
from app.services.transaction_executor import process_transaction
from tests.conftest import new_key


def post(client, user, body, key=None, headers=None):
    h = {"X-User-Id": user, "X-Idempotency-Key": key or new_key()}
    h.update(headers or {})
    return client.post("/api/v1/transactions", json=body, headers=h)


def deposit_body(account_id, amount="1000.00", **over):
    payload = {"account_id": account_id, "amount": amount, "currency": "INR",
               "kyc_verified": True, "aml_screening": "CLEAR"}
    payload.update(over)
    return {"transaction_type": "CUSTOMER_DEPOSIT", "payload": payload}


def withdraw_body(account_id, amount="100.00", **over):
    payload = {"account_id": account_id, "amount": amount, "currency": "INR",
               "beneficiary_verified": True, "beneficiary_reference": "ACC123"}
    payload.update(over)
    return {"transaction_type": "CUSTOMER_WITHDRAWAL", "payload": payload}


def p2p_body(sender, recipient, amount="100.00"):
    return {"transaction_type": "P2P_TRANSFER",
            "payload": {"sender_account_id": sender,
                        "recipient_account_id": recipient,
                        "amount": amount, "currency": "INR"}}


def assert_balanced(body):
    totals = {}
    for e in body["entries"]:
        sign = 1 if e["entry_type"] == "DEBIT" else -1
        totals[e["currency"]] = totals.get(e["currency"], 0) + sign * Decimal(e["amount"])
    assert all(v == 0 for v in totals.values()), totals


def balance(client, account_id):
    return Decimal(client.get(f"/api/v1/accounts/{account_id}/balance", headers={"X-User-Id": "ADMIN_test_reader"}).json()["balance"])


# ---------------------------------------------------------------- basics

def test_registry_lists_types(client):
    r = client.get("/api/v1/transaction-types", headers={"X-User-Id": "ADMIN_test_reader"})
    assert r.status_code == 200
    assert [t["number"] for t in r.json()][:4] == [1, 2, 3, 4]


def test_request_id_header_and_error_format(client):
    r = client.post("/api/v1/transactions", json={},
                    headers={"X-Idempotency-Key": "k"})
    assert r.status_code == 401
    err = r.json()["error"]
    assert err["type"] == "AUTHENTICATION_ERROR"
    assert err["request_id"] == r.headers["X-Request-ID"]
    assert {"type", "code", "message", "details", "timestamp"} <= err.keys()


def test_missing_idempotency_key_rejected(client):
    r = client.post("/api/v1/transactions", json={}, headers={"X-User-Id": "u"})
    assert r.status_code == 400


def test_unknown_transaction_type(client):
    r = post(client, "u", {"transaction_type": "NOPE", "payload": {}})
    assert r.status_code == 422
    assert r.json()["error"]["type"] == "UNSUPPORTED_TRANSACTION_TYPE"


def test_unknown_balance_account_404(client):
    assert client.get("/api/v1/accounts/99999999/balance", headers={"X-User-Id": "ADMIN_test_reader"}).status_code == 404


# ------------------------------------------------------------- deposit (1)

def test_bank_deposit_posts_balanced_entries(client, wallet_factory):
    wallet, owner = wallet_factory()
    r = post(client, owner, deposit_body(wallet, "2500.50"))
    assert r.status_code == 201
    body = r.json()
    assert body["status"] == "POSTED" and len(body["entries"]) == 2
    assert_balanced(body)
    assert balance(client, wallet) == Decimal("2500.5000")
    assert client.get(f"/api/v1/transactions/{body['journal_id']}",
                      headers={"X-User-Id": "ADMIN_test_reader"}).json() == body


@pytest.mark.parametrize("override,expected_type", [
    ({"kyc_verified": False}, "COMPLIANCE_REJECTED"),
    ({"aml_screening": "BLOCK"}, "COMPLIANCE_REJECTED"),
    ({"aml_screening": "REVIEW"}, "COMPLIANCE_REJECTED"),
    ({"currency": "USD"}, "ACCOUNT_INVALID"),
    ({"amount": "600000.00"}, "LIMIT_EXCEEDED"),
])
def test_bank_deposit_business_rejections(client, wallet_factory, override, expected_type):
    wallet, owner = wallet_factory()
    r = post(client, owner, deposit_body(wallet, **override))
    assert r.status_code == 422
    assert r.json()["error"]["type"] == expected_type
    assert balance(client, wallet) == 0


@pytest.mark.parametrize("amount", [0, "0", "-5", "abc", "10.12345", 10.5, None])
def test_bank_deposit_invalid_amounts(client, wallet_factory, amount):
    wallet, owner = wallet_factory()
    r = post(client, owner, deposit_body(wallet, amount))
    assert r.status_code == 422
    assert r.json()["error"]["type"] == "VALIDATION_ERROR"
    assert balance(client, wallet) == 0


def test_deposit_rejects_unknown_fields_and_missing_fields(client, wallet_factory):
    wallet, owner = wallet_factory()
    assert post(client, owner, deposit_body(wallet, surprise=1)).status_code == 422
    body = deposit_body(wallet)
    del body["payload"]["kyc_verified"]
    assert post(client, owner, body).status_code == 422


def test_deposit_to_missing_and_system_and_inactive_accounts(client, wallet_factory):
    _, owner = wallet_factory()
    assert post(client, owner, deposit_body(99999999)).status_code == 404
    assert post(client, owner, deposit_body(7)).status_code == 422  # SYS-2001
    frozen, o2 = wallet_factory(status="FROZEN")
    r = post(client, o2, deposit_body(frozen))
    assert r.status_code == 422 and r.json()["error"]["type"] == "ACCOUNT_INVALID"


def test_daily_deposit_limit(client, wallet_factory, monkeypatch):
    monkeypatch.setattr(config, "DAILY_DEPOSIT_LIMIT", Decimal("1500"))
    wallet, owner = wallet_factory()
    assert post(client, owner, deposit_body(wallet, "1000")).status_code == 201
    r = post(client, owner, deposit_body(wallet, "600"))
    assert r.status_code == 422 and r.json()["error"]["type"] == "LIMIT_EXCEEDED"
    assert post(client, owner, deposit_body(wallet, "500")).status_code == 201


# --------------------------------------------------------- card deposit (2)

def card_body(account_id, amount="1000", fee="20", **over):
    payload = {"account_id": account_id, "amount": amount, "currency": "INR",
               "kyc_verified": True, "three_ds_authenticated": True,
               "gateway_response_code": "00", "gateway_fee": fee}
    payload.update(over)
    return {"transaction_type": "CUSTOMER_DEPOSIT_CARD", "payload": payload}


def test_card_deposit_with_gateway_fee(client, wallet_factory):
    wallet, owner = wallet_factory()
    r = post(client, owner, card_body(wallet))
    assert r.status_code == 201
    body = r.json()
    assert len(body["entries"]) == 4
    assert_balanced(body)
    assert balance(client, wallet) == Decimal("1000.0000")


def test_card_deposit_without_fee_has_two_lines(client, wallet_factory):
    wallet, owner = wallet_factory()
    r = post(client, owner, card_body(wallet, fee="0"))
    assert r.status_code == 201 and len(r.json()["entries"]) == 2


@pytest.mark.parametrize("override", [
    {"gateway_response_code": "05"},
    {"three_ds_authenticated": False},
    {"kyc_verified": False},
    {"gateway_fee": "1000"},
    {"gateway_fee": "-1"},
])
def test_card_deposit_rejections(client, wallet_factory, override):
    wallet, owner = wallet_factory()
    r = post(client, owner, card_body(wallet, **override))
    assert r.status_code == 422
    assert balance(client, wallet) == 0


# -------------------------------------------------------- withdrawal (3)

def test_withdrawal_success_and_balance(client, wallet_factory):
    wallet, owner = wallet_factory(balance="1000")
    r = post(client, owner, withdraw_body(wallet, "300"))
    assert r.status_code == 201
    assert_balanced(r.json())
    assert balance(client, wallet) == Decimal("700.0000")


def test_withdrawal_insufficient_balance_details(client, wallet_factory):
    wallet, owner = wallet_factory(balance="100")
    r = post(client, owner, withdraw_body(wallet, "250"))
    assert r.status_code == 422
    err = r.json()["error"]
    assert err["type"] == "INSUFFICIENT_BALANCE" and err["code"] == "TXN_4001"
    assert err["details"]["available_balance"] == "100.0000"
    assert err["details"]["requested_amount"] == "250.0000"
    assert balance(client, wallet) == Decimal("100.0000")


def test_withdrawal_requires_ownership_and_beneficiary(client, wallet_factory):
    wallet, owner = wallet_factory(balance="500")
    assert post(client, "SOMEONE_ELSE", withdraw_body(wallet)).status_code == 403
    assert post(client, owner, withdraw_body(wallet, beneficiary_verified=False)).status_code == 422
    assert post(client, "ADMIN:ops", withdraw_body(wallet)).status_code == 201


def test_withdrawal_limits(client, wallet_factory, monkeypatch):
    wallet, owner = wallet_factory(balance="10000")
    monkeypatch.setattr(config, "MAX_WITHDRAWAL_PER_TXN", Decimal("1000"))
    r = post(client, owner, withdraw_body(wallet, "1500"))
    assert r.json()["error"]["type"] == "LIMIT_EXCEEDED"
    monkeypatch.setattr(config, "DAILY_WITHDRAWAL_LIMIT", Decimal("1200"))
    assert post(client, owner, withdraw_body(wallet, "1000")).status_code == 201
    assert post(client, owner, withdraw_body(wallet, "300")).status_code == 422


# ------------------------------------------------------------- P2P (4)

def test_p2p_transfer_moves_funds(client, wallet_factory):
    a, ua = wallet_factory(balance="1000")
    b, _ = wallet_factory()
    r = post(client, ua, p2p_body(a, b, "400"))
    assert r.status_code == 201 and len(r.json()["entries"]) == 2
    assert_balanced(r.json())
    assert balance(client, a) == Decimal("600.0000")
    assert balance(client, b) == Decimal("400.0000")


def test_p2p_with_fee_recognises_revenue(client, wallet_factory, monkeypatch):
    monkeypatch.setattr(config, "P2P_FEE_RATE", Decimal("0.02"))
    a, ua = wallet_factory(balance="1000")
    b, _ = wallet_factory()
    r = post(client, ua, p2p_body(a, b, "500"))
    assert r.status_code == 201
    body = r.json()
    assert len(body["entries"]) == 6 and (assert_balanced(body) is None)
    assert balance(client, a) == Decimal("490.0000")   # 1000 - 500 - 10 fee
    assert balance(client, b) == Decimal("500.0000")


def test_p2p_fee_counts_toward_sender_balance(client, wallet_factory, monkeypatch):
    monkeypatch.setattr(config, "P2P_FEE_RATE", Decimal("0.10"))
    a, ua = wallet_factory(balance="100")
    b, _ = wallet_factory()
    r = post(client, ua, p2p_body(a, b, "100"))   # needs 110
    assert r.status_code == 422
    assert r.json()["error"]["type"] == "INSUFFICIENT_BALANCE"


def test_p2p_rejections(client, wallet_factory):
    a, ua = wallet_factory(balance="1000")
    b, _ = wallet_factory()
    c, _ = wallet_factory(status="FROZEN")
    assert post(client, ua, p2p_body(a, a)).status_code == 422
    assert post(client, ua, p2p_body(a, c)).status_code == 422
    assert post(client, ua, p2p_body(a, 99999999)).status_code == 404
    assert post(client, "intruder", p2p_body(a, b)).status_code == 403
    assert post(client, ua, p2p_body(a, 7)).status_code == 422
    assert post(client, ua, p2p_body(a, b, "1.00001")).status_code == 422
    assert balance(client, a) == Decimal("1000.0000")


def test_p2p_cross_currency_rejected(client, wallet_factory):
    a, ua = wallet_factory(balance="1000")
    usd, _ = wallet_factory(currency="USD")
    r = post(client, ua, p2p_body(a, usd))
    assert r.status_code == 422


# ------------------------------------------------------------ idempotency

def test_retry_returns_original_response(client, wallet_factory):
    wallet, owner = wallet_factory()
    key = new_key()
    first = post(client, owner, deposit_body(wallet, "100"), key)
    second = post(client, owner, deposit_body(wallet, "100"), key)
    assert first.status_code == 201 and second.status_code == 200
    assert second.headers["Idempotent-Replayed"] == "true"
    assert second.json() == first.json()
    assert balance(client, wallet) == Decimal("100.0000")


def test_same_key_different_body_is_409(client, wallet_factory):
    wallet, owner = wallet_factory()
    key = new_key()
    assert post(client, owner, deposit_body(wallet, "100"), key).status_code == 201
    r = post(client, owner, deposit_body(wallet, "200"), key)
    assert r.status_code == 409
    assert r.json()["error"]["type"] == "IDEMPOTENCY_CONFLICT"
    assert balance(client, wallet) == Decimal("100.0000")


def test_same_key_different_users_are_independent(client, wallet_factory):
    w1, u1 = wallet_factory()
    w2, u2 = wallet_factory()
    key = new_key()
    r1 = post(client, u1, deposit_body(w1, "100"), key)
    r2 = post(client, u2, deposit_body(w2, "100"), key)
    assert r1.status_code == r2.status_code == 201
    assert r1.json()["journal_id"] != r2.json()["journal_id"]
    assert balance(client, w1) == balance(client, w2) == Decimal("100.0000")


def test_failed_request_can_be_retried_with_same_key(client, wallet_factory):
    wallet, owner = wallet_factory(balance="50")
    key = new_key()
    body = withdraw_body(wallet, "100")
    assert post(client, owner, body, key).status_code == 422
    post(client, "ADMIN:ops", deposit_body(wallet, "500"))
    retry = post(client, owner, body, key)
    assert retry.status_code == 201
    assert balance(client, wallet) == Decimal("450.0000")


def test_expired_key_creates_new_transaction(client, wallet_factory):
    wallet, owner = wallet_factory()
    key = new_key()
    first = post(client, owner, deposit_body(wallet, "100"), key)
    db = SessionLocal()
    db.execute(text("""UPDATE idempotency_keys SET expires_at = now() - interval '1 minute'
                       WHERE user_id=:u AND idempotency_key=:k"""), {"u": owner, "k": key})
    db.commit()
    db.close()
    second = post(client, owner, deposit_body(wallet, "100"), key)
    assert second.status_code == 201
    assert second.json()["journal_id"] != first.json()["journal_id"]
    assert balance(client, wallet) == Decimal("200.0000")


def test_validation_errors_do_not_consume_the_key(client, wallet_factory):
    wallet, owner = wallet_factory()
    key = new_key()
    assert post(client, owner, deposit_body(wallet, "-1"), key).status_code == 422
    assert post(client, owner, deposit_body(wallet, "10"), key).status_code == 201


# ------------------------------------------------------------ concurrency

def test_concurrent_duplicate_requests_post_exactly_once(wallet_factory):
    wallet, owner = wallet_factory()
    key = new_key()
    body = deposit_body(wallet, "250")

    def call(_):
        return process_transaction(owner, key, body)

    with ThreadPoolExecutor(max_workers=12) as pool:
        results = list(pool.map(call, range(12)))

    assert sorted(r.status_code for r in results) == [200] * 11 + [201]
    assert len({r.body["journal_id"] for r in results}) == 1

    db = SessionLocal()
    count = db.execute(text(
        "SELECT count(*) FROM journal_transactions WHERE idempotency_key=:k"),
        {"k": f"{owner}:{key}:g1"}).scalar_one()
    balance_rows = db.execute(text(
        "SELECT count(*) FROM ledger_entries WHERE account_id=:a"), {"a": wallet}).scalar_one()
    db.close()
    assert count == 1 and balance_rows == 1


def test_concurrent_withdrawals_cannot_overdraw(wallet_factory):
    wallet, owner = wallet_factory(balance="1000")
    outcomes = []

    def call(i):
        try:
            return process_transaction(
                owner, new_key(), withdraw_body(wallet, "400"))
        except ApiError as exc:
            return exc

    with ThreadPoolExecutor(max_workers=10) as pool:
        outcomes = list(pool.map(call, range(10)))

    ok = [o for o in outcomes if not isinstance(o, ApiError)]
    failed = [o for o in outcomes if isinstance(o, ApiError)]
    assert len(ok) == 2 and len(failed) == 8
    assert all(f.error_type == "INSUFFICIENT_BALANCE" for f in failed)

    db = SessionLocal()
    bal = db.execute(text("""
        SELECT COALESCE(SUM(CASE WHEN entry_type='DEBIT' THEN amount ELSE -amount END),0)
        FROM ledger_entries WHERE account_id=:a"""), {"a": wallet}).scalar_one()
    db.close()
    assert bal == Decimal("200.0000")


def test_concurrent_p2p_both_directions_no_deadlock(wallet_factory):
    a, ua = wallet_factory(balance="5000")
    b, ub = wallet_factory(balance="5000")

    def call(i):
        sender, recipient, user = (a, b, ua) if i % 2 == 0 else (b, a, ub)
        return process_transaction(user, new_key(), p2p_body(sender, recipient, "10"))

    with ThreadPoolExecutor(max_workers=16) as pool:
        results = list(pool.map(call, range(40)))

    assert all(r.status_code == 201 for r in results)


def test_more_concurrent_requests_than_pool_connections_do_not_starve(wallet_factory):
    """Each request uses two connections; the admission gate prevents the
    hold-and-wait pool starvation that 60 simultaneous callers would cause."""

    a, ua = wallet_factory(balance="100000")
    b, _ = wallet_factory()

    def call(i):
        return process_transaction(ua, new_key(), p2p_body(a, b, "1"))

    with ThreadPoolExecutor(max_workers=60) as pool:
        results = list(pool.map(call, range(60)))

    assert all(r.status_code == 201 for r in results)
