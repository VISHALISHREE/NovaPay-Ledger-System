"""Phase 2 / Part C: executable evidence for the case-study questions that ask for a demonstration or a test.

Case study 2 (Revolut): IEEE 754 versus Decimal for a JPY -> KWD conversion, with a concrete expected/actual.
Case study 4 (Razorpay): the double-refund race reproduced WITHOUT concurrency controls (on scratch tables, so no real
ledger data is touched), then prevented by pessimistic locking and by SERIALIZABLE isolation (same scenario, both
SQL variants), then by the real ledger; plus the refund-ratio circuit breaker (question 4).

The scratch tables live in a throw-away schema that each test creates and drops.
"""

import threading
from concurrent.futures import ThreadPoolExecutor
from decimal import ROUND_HALF_EVEN, Decimal, getcontext

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app import config
from app.database import SessionLocal, engine
from app.errors import ApiError
from app.services import ops_service, refund_breaker
from app.services.transaction_executor import process_transaction
from tests.conftest import new_key
from tests.integration.test_api_transactions import assert_balanced, balance
from tests.integration.test_refunds import pay, refund
from tests.integration.test_transaction_types import ADMIN


# ============================================================ case study 2: floating point vs Decimal (JPY -> KWD)

JPY_TO_KWD = Decimal("0.002029")     # illustrative rate, not a market quote


def test_float_fails_where_decimal_is_exact_for_jpy_to_kwd():
    # 1. classic representation error
    assert 0.1 + 0.2 != 0.3
    assert Decimal("0.1") + Decimal("0.2") == Decimal("0.3")

    # 2. accumulation: one million conversions of JPY 7 at the illustrative rate.
    #    Expected (exact): 7 * 0.002029 = 0.014203 KWD each, so 14,203.000000 KWD in total.
    n, jpy = 1_000_000, 7
    f_total = 0.0
    f_rate = float(JPY_TO_KWD)
    for _ in range(n):
        f_total += jpy * f_rate
    d_total = sum((Decimal(jpy) * JPY_TO_KWD for _ in range(n)), Decimal(0))
    assert d_total == Decimal("14203.000000")                       # exact
    assert Decimal(f_total) != d_total                              # float is NOT exact
    error = abs(Decimal(f_total) - d_total)
    assert error > 0                                                # an unexplained surplus/deficit, as at Revolut
    assert error < Decimal("0.001")                                 # tiny per run, but it accumulates with volume

    # 3. rounding to KWD's three decimals leaves a sub-unit residue that must be accounted for, not lost
    exact = Decimal(jpy) * JPY_TO_KWD                               # 0.014203
    booked = exact.quantize(Decimal("0.001"), rounding=ROUND_HALF_EVEN)
    assert (exact, booked, exact - booked) == (Decimal("0.014203"), Decimal("0.014"), Decimal("0.000203"))
    assert getcontext().prec >= 28                                  # default context, no float anywhere in the ledger path


# ============================================================ case study 4: the double-refund race on scratch tables

SCHEMA = "c4_demo"
PAYMENT = Decimal("5000")


@pytest.fixture
def scratch():
    with engine.begin() as c:
        c.execute(text(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE"))
        c.execute(text(f"CREATE SCHEMA {SCHEMA}"))
        c.execute(text(f"CREATE TABLE {SCHEMA}.payments (id int PRIMARY KEY, amount numeric(19,4) NOT NULL)"))
        c.execute(text(f"CREATE TABLE {SCHEMA}.refunds (id serial PRIMARY KEY, payment_id int NOT NULL, amount numeric(19,4) NOT NULL)"))
        c.execute(text(f"CREATE TABLE {SCHEMA}.wallet (id int PRIMARY KEY, balance numeric(19,4) NOT NULL)"))
        c.execute(text(f"INSERT INTO {SCHEMA}.payments VALUES (1, :a)"), {"a": PAYMENT})
        c.execute(text(f"INSERT INTO {SCHEMA}.wallet VALUES (1, 0)"))
    yield
    with engine.begin() as c:
        c.execute(text(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE"))


def _totals():
    with engine.connect() as c:
        refunded = c.execute(text(f"SELECT COALESCE(SUM(amount),0) FROM {SCHEMA}.refunds")).scalar_one()
        wallet = c.execute(text(f"SELECT balance FROM {SCHEMA}.wallet WHERE id = 1")).scalar_one()
    return Decimal(refunded), Decimal(wallet)


def _run_two(fn):
    barrier = threading.Barrier(2, timeout=20)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(fn, barrier) for _ in range(2)]
        return [f.result() for f in futures]


def _refund_body(conn, barrier, between_check_and_write):
    """The refund endpoint of the scenario: 'has this transaction been refunded already?' then insert + credit."""
    already = Decimal(conn.execute(text(f"SELECT COALESCE(SUM(amount),0) FROM {SCHEMA}.refunds WHERE payment_id = 1")).scalar_one())
    if already + PAYMENT > PAYMENT:
        return "REJECTED"
    if between_check_and_write:
        barrier.wait()                                   # force the interleaving: both checks run before either write
    conn.execute(text(f"INSERT INTO {SCHEMA}.refunds (payment_id, amount) VALUES (1, :a)"), {"a": PAYMENT})
    conn.execute(text(f"UPDATE {SCHEMA}.wallet SET balance = balance + :a WHERE id = 1"), {"a": PAYMENT})
    return "REFUNDED"


def test_without_controls_two_concurrent_refunds_pay_out_twice(scratch):
    """The vulnerability: READ COMMITTED, no lock. Both requests pass the check, the customer receives INR 10,000."""
    def unprotected(barrier):
        with engine.begin() as conn:                     # default READ COMMITTED
            return _refund_body(conn, barrier, between_check_and_write=True)

    assert sorted(_run_two(unprotected)) == ["REFUNDED", "REFUNDED"]
    refunded, wallet = _totals()
    assert refunded == Decimal("10000") and wallet == Decimal("10000")        # 2 x INR 5,000 against one INR 5,000 payment
    assert refunded - PAYMENT == Decimal("5000")                              # the trial-balance discrepancy in the scenario


def test_pessimistic_locking_prevents_the_double_refund(scratch):
    """Strategy 1: SELECT ... FOR UPDATE on the payment row serialises the two requests (what the ledger does)."""
    def locked(barrier):
        barrier.wait()                                   # start together
        with engine.begin() as conn:
            conn.execute(text(f"SELECT id FROM {SCHEMA}.payments WHERE id = 1 FOR UPDATE"))   # the second request waits here
            return _refund_body(conn, barrier, between_check_and_write=False)

    assert sorted(_run_two(locked)) == ["REFUNDED", "REJECTED"]
    refunded, wallet = _totals()
    assert refunded == PAYMENT and wallet == PAYMENT


def test_serializable_isolation_prevents_the_double_refund_but_needs_a_retry(scratch):
    """Strategy 2: SERIALIZABLE. Both interleave exactly as in the vulnerable run; PostgreSQL aborts one with SQLSTATE
    40001 and the client retries, after which the retry sees the committed refund and is rejected."""
    outcomes = []
    lock = threading.Lock()

    def serializable(barrier):
        attempt = 0
        while True:
            attempt += 1
            try:
                with engine.connect().execution_options(isolation_level="SERIALIZABLE") as conn:
                    with conn.begin():
                        result = _refund_body(conn, barrier if attempt == 1 else None, between_check_and_write=(attempt == 1))
                with lock:
                    outcomes.append((result, attempt))
                return result
            except DBAPIError as exc:
                if getattr(exc.orig, "sqlstate", None) != "40001":
                    raise
                with lock:
                    outcomes.append(("SERIALIZATION_FAILURE", attempt))      # the retry loop the strategy requires

    results = _run_two(serializable)
    assert sorted(results) == ["REFUNDED", "REJECTED"]
    assert any(o[0] == "SERIALIZATION_FAILURE" for o in outcomes), "one of the two must have been aborted with 40001"
    refunded, wallet = _totals()
    assert refunded == PAYMENT and wallet == PAYMENT


def test_real_ledger_double_refund_yields_exactly_one_refund(client, wallet_factory):
    """The same INR 5,000-style scenario against the real engine (locks + derived refunded total)."""
    w, u, original = pay(client, wallet_factory)
    body = {"transaction_type": "REFUND_FULL",
            "payload": {"original_journal_id": original, "currency": "INR", "reason": "race"}}
    barrier = threading.Barrier(2, timeout=20)

    def call(_):
        barrier.wait()
        try:
            return process_transaction(ADMIN, new_key(), body)
        except ApiError as exc:
            return exc

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(call, range(2)))
    assert sum(not isinstance(r, ApiError) for r in results) == 1
    assert balance(client, w) == Decimal("5000.0000")                # paid 1,020 (1,000 + 2% fee), refunded 1,000 + fee share: net back to 5,000


# ============================================================ case study 4 q4: refund-ratio circuit breaker

@pytest.fixture
def breaker(monkeypatch):
    monkeypatch.setattr(config, "REFUND_BREAKER_ENABLED", True)
    monkeypatch.setattr(config, "REFUND_BREAKER_MIN_PAYMENTS", 1)
    db = SessionLocal()
    try:
        refund_breaker.reset(db, "TEST")
    finally:
        db.close()
    yield
    db = SessionLocal()
    try:
        refund_breaker.reset(db, "TEST")
        db.execute(text("UPDATE ops_alerts SET status='RESOLVED' WHERE status='OPEN'"))
        db.commit()
    finally:
        db.close()
    ops_service.invalidate_mode_cache()


def _projected(amount):
    db = SessionLocal()
    try:
        v = refund_breaker.window_volumes(db, "INR")
    finally:
        db.close()
    return (v["refunds_volume"] + Decimal(amount)) / v["payments_volume"]


def test_breaker_stays_closed_below_threshold_and_state_is_derived_from_the_ledger(client, wallet_factory, breaker, monkeypatch):
    w, u, original = pay(client, wallet_factory)
    monkeypatch.setattr(config, "REFUND_BREAKER_RATIO", _projected("1000") + Decimal("0.01"))
    r = refund(client, original)
    assert r.status_code == 201
    assert_balanced(r.json())
    db = SessionLocal()
    try:
        st = refund_breaker.status(db)
    finally:
        db.close()
    assert st["state"] == "CLOSED" and Decimal(st["window"]["refunds_volume"]) >= Decimal("1000")


def test_breaker_trips_blocks_every_refund_alerts_and_only_an_operator_resets_it(client, wallet_factory, breaker, monkeypatch):
    w, u, original = pay(client, wallet_factory)
    w2, u2, other = pay(client, wallet_factory)
    monkeypatch.setattr(config, "REFUND_BREAKER_RATIO", _projected("1000") - Decimal("0.0001"))
    before = balance(client, w)
    r = refund(client, original)                                     # would exceed the threshold -> trips, rejected
    assert r.status_code == 503 and r.headers["Retry-After"] == str(config.REFUND_BREAKER_RETRY_AFTER)
    assert balance(client, w) == before                              # nothing posted

    db = SessionLocal()
    try:
        assert refund_breaker.state(db)["state"] == "OPEN"
        alerts = [a for a in ops_service.list_alerts(db, "OPEN") if a["category"] == "REFUND_BREAKER"]
    finally:
        db.close()
    assert alerts and alerts[0]["severity"] == "CRITICAL"

    monkeypatch.setattr(config, "REFUND_BREAKER_RATIO", Decimal("1000"))   # even a harmless refund is now blocked
    assert refund(client, other, "100").status_code == 503

    admin_get = client.get("/api/v1/admin/refund-breaker", headers={"X-User-Id": "ADMIN_ops"})
    assert admin_get.status_code == 200 and admin_get.json()["state"] == "OPEN"
    reset = client.post("/api/v1/admin/refund-breaker/reset", json={"reason": "reviewed"}, headers={"X-User-Id": "ADMIN_ops"})
    assert reset.status_code == 200 and reset.json()["state"] == "CLOSED"
    assert refund(client, other, "100").status_code == 201           # refunds flow again


def test_breaker_needs_a_minimum_number_of_payments_and_can_be_disabled(client, wallet_factory, breaker, monkeypatch):
    w, u, original = pay(client, wallet_factory)
    monkeypatch.setattr(config, "REFUND_BREAKER_RATIO", Decimal("0"))        # any refund exceeds 0 ...
    monkeypatch.setattr(config, "REFUND_BREAKER_MIN_PAYMENTS", 10**9)        # ... but the sample is too small to judge
    assert refund(client, original).status_code == 201
    w2, u2, original2 = pay(client, wallet_factory)
    monkeypatch.setattr(config, "REFUND_BREAKER_MIN_PAYMENTS", 1)
    monkeypatch.setattr(config, "REFUND_BREAKER_ENABLED", False)
    assert refund(client, original2).status_code == 201                      # disabled -> never trips


def test_breaker_rejection_uses_the_standard_error_body(client, wallet_factory, breaker, monkeypatch):
    """A rejected refund keeps the standard error body (503 SERVICE_UNAVAILABLE, TXN_5030, Retry-After)."""
    w, u, original = pay(client, wallet_factory)
    monkeypatch.setattr(config, "REFUND_BREAKER_RATIO", Decimal("0"))
    r = refund(client, original)
    body = r.json()["error"]
    assert r.status_code == 503 and body["type"] == "SERVICE_UNAVAILABLE" and body["code"] == "TXN_5030"
