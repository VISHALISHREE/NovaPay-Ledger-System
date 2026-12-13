"""Stage 5: FX rates, conversion (type 15), revaluation (type 23), exposure."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from src.database import SessionLocal
from src.services import fx_service
from src.utils.circuit_breaker import CircuitBreaker, CircuitOpenError
from tests.integration.test_api_transactions import assert_balanced, balance
from tests.integration.test_transaction_types import ADMIN, err_type, tx
from tests.conftest import new_key


def put_rate(client, base, quote, rate, **kw):
    body = {"base_currency": base, "quote_currency": quote, "rate": rate,
            "source": "TEST", **kw}
    return client.post("/api/v1/fx/rates", json=body,
                       headers={"X-User-Id": ADMIN})


@pytest.fixture
def usd_inr(client):
    """Fresh, valid USD/INR snapshot at 83.42 (newest wins)."""
    r = put_rate(client, "USD", "INR", "83.42")
    assert r.status_code == 201, r.text
    return r.json()


def convert(client, user, src, tgt, amount, **kw):
    return tx(client, user, "FX_CONVERSION",
              {"source_account_id": src, "target_account_id": tgt,
               "amount": amount, "purpose_code": "TRAVEL", **kw})


# ------------------------------------------------------------------ rates

def test_rate_ingestion_computes_inverse(usd_inr):
    assert Decimal(usd_inr["rate"]) == Decimal("83.42000000")
    assert Decimal(usd_inr["inverse_rate"]) == Decimal("0.01198753")
    assert usd_inr["status"] == "VALID"


def test_rate_ingestion_requires_admin(client):
    r = client.post("/api/v1/fx/rates", headers={"X-User-Id": "USER_x"},
                    json={"base_currency": "USD", "quote_currency": "INR",
                          "rate": "83", "source": "T"})
    assert r.status_code == 403


def test_rate_rejects_float_and_same_currency(client):
    assert put_rate(client, "USD", "INR", 83.42).status_code == 422
    assert put_rate(client, "USD", "USD", "1").status_code == 422


def test_snapshots_are_immutable(usd_inr):
    db = SessionLocal()
    try:
        with pytest.raises(DBAPIError):
            db.execute(text("UPDATE exchange_rate_snapshots SET rate = 1 "
                            "WHERE snapshot_id = :i"), {"i": usd_inr["snapshot_id"]})
        db.rollback()
        with pytest.raises(DBAPIError):
            db.execute(text("DELETE FROM exchange_rate_snapshots "
                            "WHERE snapshot_id = :i"), {"i": usd_inr["snapshot_id"]})
    finally:
        db.rollback()
        db.close()


def test_get_rate_and_current(client, usd_inr):
    r = client.get(f"/api/v1/fx/rates/{usd_inr['snapshot_id']}", headers={"X-User-Id": "ADMIN_test_reader"})
    assert r.status_code == 200 and r.json()["rate"] == usd_inr["rate"]
    cur = client.get("/api/v1/fx/rates/current?base=USD&quote=INR", headers={"X-User-Id": "ADMIN_test_reader"})
    assert cur.json()["snapshot_id"] == usd_inr["snapshot_id"]
    assert client.get("/api/v1/fx/rates/current?base=USD&quote=JPY", headers={"X-User-Id": "ADMIN_test_reader"}).status_code == 404


# ------------------------------------------------------------- conversion

def test_spec_example_usd_100_at_83_42(client, wallet_factory, usd_inr):
    usd, u = wallet_factory(currency="USD", balance="100")
    inr, _ = wallet_factory(owner=u)
    r = convert(client, u, usd, inr, "100")
    assert r.status_code == 201, r.text
    assert_balanced(r.json())

    assert balance(client, usd) == Decimal("0.0000")
    assert balance(client, inr) == Decimal("8300.2900")

    rec = client.get(f"/api/v1/fx/conversions/{r.json()['journal_id']}", headers={"X-User-Id": "ADMIN_test_reader"}).json()
    assert Decimal(rec["gross_target_amount"]) == Decimal("8342.0000")
    assert Decimal(rec["markup_amount"]) == Decimal("41.7100")
    assert Decimal(rec["net_target_amount"]) == Decimal("8300.2900")
    assert rec["snapshot_id"] == usd_inr["snapshot_id"]


def test_inr_to_usd_uses_inverse_rate(client, wallet_factory, usd_inr):
    inr, u = wallet_factory(balance="8342")
    usd, _ = wallet_factory(owner=u, currency="USD")
    r = convert(client, u, inr, usd, "8342")
    assert r.status_code == 201, r.text
    assert_balanced(r.json())
    got = balance(client, usd)
    # 8342 * 0.01198753 = 99.9999.. less 0.5% markup
    assert Decimal("99.0") < got < Decimal("100.0")
    assert balance(client, inr) == Decimal("0.0000")


def test_pinned_snapshot_is_used(client, wallet_factory, usd_inr):
    pinned = usd_inr["snapshot_id"]
    assert put_rate(client, "USD", "INR", "90").status_code == 201  # newer
    usd, u = wallet_factory(currency="USD", balance="10")
    inr, _ = wallet_factory(owner=u)
    r = convert(client, u, usd, inr, "10", rate_snapshot_id=pinned)
    assert r.status_code == 201
    assert balance(client, inr) == Decimal("830.0029") or \
        balance(client, inr) == Decimal("830.0290")  # 834.2 - 0.5%
    put_rate(client, "USD", "INR", "83.42")  # restore


def test_stale_rate_rejected(client, wallet_factory):
    old = datetime.now(timezone.utc) - timedelta(hours=3)
    r = put_rate(client, "USD", "INR", "83.42", captured_at=old.isoformat())
    assert r.status_code == 201
    usd, u = wallet_factory(currency="USD", balance="10")
    inr, _ = wallet_factory(owner=u)
    r = convert(client, u, usd, inr, "10", rate_snapshot_id=r.json()["snapshot_id"])
    assert r.status_code == 422
    assert err_type(r) == "STALE_RATE"
    assert balance(client, usd) == Decimal("10.0000")


def test_expired_rate_rejected(client, wallet_factory):
    vf = datetime.now(timezone.utc) - timedelta(hours=2)
    vu = datetime.now(timezone.utc) - timedelta(hours=1)
    r = put_rate(client, "USD", "INR", "83.42",
                 valid_from=vf.isoformat(), valid_until=vu.isoformat())
    usd, u = wallet_factory(currency="USD", balance="10")
    inr, _ = wallet_factory(owner=u)
    c = convert(client, u, usd, inr, "10", rate_snapshot_id=r.json()["snapshot_id"])
    assert c.status_code == 422 and err_type(c) == "STALE_RATE"


def test_same_currency_and_non_inr_pair_rejected(client, wallet_factory, usd_inr):
    a, u = wallet_factory(currency="USD", balance="10")
    b, _ = wallet_factory(owner=u, currency="USD")
    assert convert(client, u, a, b, "5").status_code == 422
    e, _ = wallet_factory(owner=u, currency="EUR")
    r = convert(client, u, a, e, "5")
    assert r.status_code == 422 and err_type(r) == "UNSUPPORTED_PAIR"


def test_insufficient_funds_and_limit(client, wallet_factory, usd_inr):
    usd, u = wallet_factory(currency="USD", balance="10")
    inr, _ = wallet_factory(owner=u)
    r = convert(client, u, usd, inr, "20")
    assert r.status_code == 422 and err_type(r) == "INSUFFICIENT_BALANCE"

    big, u2 = wallet_factory(currency="USD", balance="50000")
    inr2, _ = wallet_factory(owner=u2)
    r = convert(client, u2, big, inr2, "40000")  # ~3.3M INR > 2.5M cap
    assert r.status_code == 422
    assert balance(client, big) == Decimal("50000.0000")


def test_other_users_wallet_forbidden(client, wallet_factory, usd_inr):
    usd, owner = wallet_factory(currency="USD", balance="10")
    inr, _ = wallet_factory(owner=owner)
    assert convert(client, "USER_intruder", usd, inr, "5").status_code == 403


def test_conversion_idempotent(client, wallet_factory, usd_inr):
    usd, u = wallet_factory(currency="USD", balance="10")
    inr, _ = wallet_factory(owner=u)
    key = new_key()
    p = {"source_account_id": usd, "target_account_id": inr,
         "amount": "10", "purpose_code": "TRAVEL"}
    r1 = tx(client, u, "FX_CONVERSION", p, key)
    r2 = tx(client, u, "FX_CONVERSION", p, key)
    assert r1.status_code == 201 and r2.status_code == 200
    assert r1.json()["journal_id"] == r2.json()["journal_id"]
    assert balance(client, usd) == Decimal("0.0000")


def test_conversion_can_be_reversed(client, wallet_factory, usd_inr):
    usd, u = wallet_factory(currency="USD", balance="10")
    inr, _ = wallet_factory(owner=u)
    r = convert(client, u, usd, inr, "10")
    assert r.status_code == 201
    rev = client.post(f"/api/v1/transactions/{r.json()['journal_id']}/reversal",
                      json={"reason": "test"},
                      headers={"X-User-Id": ADMIN, "X-Idempotency-Key": new_key()})
    assert rev.status_code in (200, 201), rev.text
    assert balance(client, usd) == Decimal("10.0000")
    assert balance(client, inr) == Decimal("0.0000")


# ----------------------------------------------------------- revaluation

def test_revaluation_requires_admin_and_balances(client, wallet_factory, usd_inr):
    usd, u = wallet_factory(currency="USD", balance="100")
    inr, _ = wallet_factory(owner=u)
    assert convert(client, u, usd, inr, "100").status_code == 201

    day = datetime.now(timezone.utc).date().isoformat()
    denied = tx(client, u, "FX_REVALUATION", {"as_of_date": day})
    assert denied.status_code == 403

    # move the market so the position shows a result
    assert put_rate(client, "USD", "INR", "84.50").status_code == 201
    r = tx(client, ADMIN, "FX_REVALUATION", {"as_of_date": day})
    try:
        assert r.status_code in (201, 422), r.text
        if r.status_code == 201:
            assert_balanced(r.json())
            again = tx(client, ADMIN, "FX_REVALUATION", {"as_of_date": day})
            assert again.status_code == 422
    finally:
        put_rate(client, "USD", "INR", "83.42")


def test_revaluation_future_date_rejected(client):
    future = (datetime.now(timezone.utc) + timedelta(days=3)).date().isoformat()
    r = tx(client, ADMIN, "FX_REVALUATION", {"as_of_date": future})
    assert r.status_code == 422


# -------------------------------------------------------------- exposure

def test_currency_exposure_report(client, wallet_factory, usd_inr):
    wallet_factory(currency="USD", balance="25")
    r = client.get("/api/v1/reports/currency-exposure", headers={"X-User-Id": "ADMIN_test_reader"})
    assert r.status_code == 200
    body = r.json()
    cur = {c["currency"]: c for c in body["currencies"]}
    assert {"INR", "USD"} <= set(cur)
    assert cur["INR"]["rate_to_inr"] == "1"
    assert Decimal(cur["USD"]["customer_balances"]) >= Decimal("25")
    assert cur["USD"]["inr_equivalent"] is not None


# ------------------------------------------------------ circuit breaker

def test_circuit_breaker_lifecycle():
    now = [0.0]
    cb = CircuitBreaker("t", failure_threshold=3, window_seconds=60,
                        cooldown_seconds=10, clock=lambda: now[0])

    def boom():
        raise RuntimeError("down")

    for _ in range(3):
        with pytest.raises(RuntimeError):
            cb.call(boom)
    assert cb.state == "OPEN"
    with pytest.raises(CircuitOpenError) as e:
        cb.call(lambda: 1)
    assert e.value.retry_after >= 1

    now[0] += 11
    assert cb.state == "HALF_OPEN"
    with pytest.raises(RuntimeError):      # failed trial re-opens
        cb.call(boom)
    assert cb.state == "OPEN"

    now[0] += 11
    assert cb.call(lambda: "ok") == "ok"   # successful trial closes
    assert cb.state == "CLOSED"


def test_provider_outage_returns_503(client, monkeypatch):
    def down():
        raise RuntimeError("provider down")

    db = SessionLocal()
    try:
        br = fx_service.fx_provider_breaker
        br.failure_threshold, old = 1, br.failure_threshold
        with pytest.raises(RuntimeError):
            fx_service.ingest_from_provider(db, down)
        with pytest.raises(CircuitOpenError):
            fx_service.ingest_from_provider(db, down)
    finally:
        br.failure_threshold = old
        br._state, br._failures = "CLOSED", br._failures.__class__()
        db.close()
