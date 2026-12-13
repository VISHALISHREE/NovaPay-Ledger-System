"""Phase 1 / Part B scenario 1 (spec B6): the end-of-day merchant settlement run."""

import csv
import io
import random
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import text

from src import config, integrations
from src.database import SessionLocal
from src.errors import ApiError
from src.services import settlement_service
from tests.conftest import new_key
from tests.integration.test_api_transactions import assert_balanced, deposit_body, post
from tests.integration.test_transaction_types import ADMIN, cb, err_type, qr, tx

D = Decimal


def run_date():
    """A far-future date with NO settlement run yet. (A bare random pick collided with an earlier COMPLETED run about 1 time in
    12 on a long-lived database, and that run did not include the merchant just created: an intermittent false failure.)"""
    db = SessionLocal()
    try:
        while True:
            d = date(2100, 1, 1) + timedelta(days=random.randint(0, 20000))
            if not db.execute(text("SELECT 1 FROM settlement_runs WHERE run_date = :d"), {"d": d}).first():
                return d
    finally:
        db.close()


def merchant(name):
    mid = f"MERCH-T{uuid.uuid4().hex[:8].upper()}"
    db = SessionLocal()
    try:
        db.execute(text("INSERT INTO merchants (merchant_id, name, mcc, status) VALUES (:m, :n, '5411', 'ACTIVE')"), {"m": mid, "n": name})
        db.commit()
    finally:
        db.close()
    return mid


def pay(client, wallet, owner, mid, amount):
    r = tx(client, owner, "MERCHANT_PAYMENT_QR", qr(wallet, merchant=mid, amount=str(amount)))
    assert r.status_code == 201, r.text
    return r.json()["journal_id"]


def run(client, d=None, who=ADMIN):
    r = client.post("/api/v1/settlements/runs", json={"run_date": (d or run_date()).isoformat()}, headers={"X-User-Id": who})
    return r


def line_for(rep, mid, currency="INR"):
    return next((l for l in rep["lines"] if l["merchant_id"] == mid and l["currency"] == currency), None)


@pytest.fixture
def customer(client, wallet_factory):
    wallet, owner = wallet_factory()
    assert post(client, ADMIN, deposit_body(wallet, "400000.00")).status_code == 201
    return wallet, owner


def test_settlement_aggregates_by_merchant_deducts_fee_and_gst_separately_and_trial_balance_balances(client, customer):
    wallet, owner = customer
    a, b = merchant("Alpha Stores"), merchant("Bravo Cafe")
    for _ in range(3):
        pay(client, wallet, owner, a, 1000)
    for _ in range(2):
        pay(client, wallet, owner, b, 500)
    r = run(client)
    assert r.status_code == 201, r.text
    rep = r.json()
    assert rep["status"] == "COMPLETED" and rep["summary"]["trial_balance_balanced"] is True
    assert rep["trial_balance"]["before"]["balanced"] and rep["trial_balance"]["after"]["balanced"]       # BEFORE and AFTER both balance

    fee_rate, gst_rate = config.SETTLEMENT_FEE_RATE, config.SETTLEMENT_GST_RATE
    la = line_for(rep, a)
    fee = (D("3000") * fee_rate).quantize(D("0.0001")); gst = (fee * gst_rate).quantize(D("0.0001"))
    assert la["merchant_name"] == "Alpha Stores" and la["status"] == "SETTLED"
    assert (la["gross_amount"], la["fee_deducted"], la["gst"]) == (format(D("3000"), ".4f"), format(fee, ".4f"), format(gst, ".4f"))
    assert la["net_settlement"] == format(D("3000") - fee - gst, ".4f")
    lb = line_for(rep, b)
    assert lb["gross_amount"] == "1000.0000" and lb["settlement_reference"] != la["settlement_reference"]
    assert la["settlement_reference"].startswith("SETL-") and len(la["settlement_reference"]) <= 40

    # the journal: payable cleared, bank transfer outgoing, fee and GST as separate lines, balanced
    j = client.get(f"/api/v1/transactions/{la['journal_id']}", headers={"X-User-Id": ADMIN}).json()
    assert_balanced(j)
    by = {e["narrative"]: (e["entry_type"], D(e["amount"])) for e in j["entries"]}
    assert by["Merchant payable settled"] == ("DEBIT", D("3000"))
    assert by["Merchant bank transfer (outgoing)"] == ("CREDIT", D("3000") - fee - gst)
    assert by["Platform transaction fee deducted"] == ("CREDIT", fee) and by["GST deducted"] == ("CREDIT", gst)
    assert j["transaction_type"] == "MERCHANT_SETTLEMENT"

    # nothing is settled twice: a later run finds nothing for these merchants
    rep2 = run(client).json()
    assert line_for(rep2, a) is None and line_for(rep2, b) is None
    # the same date again returns the same completed report, unchanged
    again = client.post("/api/v1/settlements/runs", json={"run_date": rep["run_date"]}, headers={"X-User-Id": ADMIN}).json()
    assert again["run_id"] == rep["run_id"] and line_for(again, a)["settlement_reference"] == la["settlement_reference"]

    # the report as CSV (formula-injection safe) and by id
    csv_text = client.get(f"/api/v1/settlements/runs/{rep['run_id']}/report.csv", headers={"X-User-Id": ADMIN}).text
    rows = list(csv.DictReader(io.StringIO(csv_text)))
    row = next(r for r in rows if r["merchant_id"] == a)
    assert row["merchant_name"] == "Alpha Stores" and row["settlement_reference"] == la["settlement_reference"]
    assert {"gross_transaction_amount", "fee_deducted", "gst", "net_settlement"} <= set(rows[0])
    assert client.get(f"/api/v1/settlements/runs/{rep['run_id']}", headers={"X-User-Id": ADMIN}).json()["run_id"] == rep["run_id"]


def test_merchant_abc_three_chargebacks_totalling_8500_are_netted_from_the_settlement(client, customer):
    wallet, owner = customer
    abc = merchant("Merchant ABC")
    originals = [pay(client, wallet, owner, abc, 5000) for _ in range(4)]            # gross 20,000
    for original, amount in zip(originals, ("3000", "3000", "2500")):                  # 3 chargebacks = INR 8,500
        r = tx(client, ADMIN, "CHARGEBACK", cb(original, amount))
        assert r.status_code == 201, r.text
    rep = run(client).json()
    l = line_for(rep, abc)
    assert l["status"] == "SETTLED" and l["gross_amount"] == "20000.0000" and l["returns_netted"] == "8500.0000"
    fee = (D("20000") * config.SETTLEMENT_FEE_RATE).quantize(D("0.0001")); gst = (fee * config.SETTLEMENT_GST_RATE).quantize(D("0.0001"))
    assert D(l["net_settlement"]) == D("20000") - D("8500") - fee - gst
    assert rep["trial_balance"]["after"]["balanced"]
    assert line_for(run(client).json(), abc) is None                                   # chargebacks are not netted twice


def test_negative_net_is_carried_forward_to_the_next_days_settlement(client, customer):
    wallet, owner = customer
    m = merchant("Delta Traders")
    original = pay(client, wallet, owner, m, 1000)
    assert tx(client, ADMIN, "CHARGEBACK", cb(original, "1000")).status_code == 201       # the merchant earns nothing today
    rep = run(client).json()
    l = line_for(rep, m)
    assert l["status"] == "CARRIED_FORWARD" and l["journal_id"] is None and l["settlement_reference"] is None
    assert D(l["net_settlement"]) < 0 and "carried forward" in l["detail"]
    assert rep["summary"]["merchants_carried_forward"] >= 1 and rep["trial_balance"]["after"]["balanced"]
    # next day: new business arrives; the carried-forward amount is part of the position and is netted
    pay(client, wallet, owner, m, 10000)
    rep2 = run(client).json()
    l2 = line_for(rep2, m)
    assert l2["status"] == "SETTLED" and l2["gross_amount"] == "11000.0000" and l2["returns_netted"] == "1000.0000"
    fee = (D("11000") * config.SETTLEMENT_FEE_RATE).quantize(D("0.0001")); gst = (fee * config.SETTLEMENT_GST_RATE).quantize(D("0.0001"))
    assert D(l2["net_settlement"]) == D("10000") - fee - gst


def test_reversed_payments_are_not_settled_and_refunds_are_netted(client, customer):
    wallet, owner = customer
    m = merchant("Echo Electronics")
    p1 = pay(client, wallet, owner, m, 2000)
    p2 = pay(client, wallet, owner, m, 3000)
    assert client.post(f"/api/v1/transactions/{p1}/reversal", json={"reason": "duplicate"},
                       headers={"X-User-Id": ADMIN, "X-Idempotency-Key": new_key()}).status_code == 201
    r = tx(client, ADMIN, "REFUND_PARTIAL", {"original_journal_id": p2, "currency": "INR", "reason": "return", "amount": "500", "fee_policy": "NONE"})
    assert r.status_code == 201, r.text
    l = line_for(run(client).json(), m)
    assert l["gross_amount"] == "3000.0000" and l["returns_netted"] == "500.0000"


def test_bank_outage_fails_the_run_without_settling_and_recovery_settles(client, customer):
    wallet, owner = customer
    m = merchant("Foxtrot Foods")
    pay(client, wallet, owner, m, 1500)
    integrations.set_bank_provider(lambda *a: (_ for _ in ()).throw(integrations.ExternalServiceError("bank", "down")))
    try:
        r = run(client)
        assert r.status_code == 503 and "Retry-After" in r.headers
        db = SessionLocal()
        try:
            assert db.execute(text("SELECT count(*) FROM settlement_items si JOIN settlement_lines sl ON sl.run_id = si.run_id AND sl.merchant_id = :m"),
                              {"m": m}).scalar_one() == 0
        finally:
            db.close()
    finally:
        integrations.set_bank_provider(integrations._simulated_bank)
        integrations.reset_breakers()
    l = line_for(run(client).json(), m)
    assert l and l["status"] == "SETTLED" and l["gross_amount"] == "1500.0000"


def test_concurrent_runs_for_the_same_date_settle_each_merchant_once(client, customer):
    wallet, owner = customer
    m = merchant("Golf Gadgets")
    pay(client, wallet, owner, m, 700)
    d = run_date()

    def go(_):
        try:
            return settlement_service.run_settlement(d, ADMIN)["run_id"]
        except ApiError as exc:
            return exc.error_type

    with ThreadPoolExecutor(3) as ex:
        results = list(ex.map(go, range(3)))
    ids = {r for r in results if len(r) == 36}
    assert len(ids) == 1                                                             # one run; the others saw it running/completed
    db = SessionLocal()
    try:
        assert db.execute(text("SELECT count(*) FROM settlement_lines WHERE merchant_id = :m AND status = 'SETTLED'"), {"m": m}).scalar_one() == 1
        assert db.execute(text("SELECT count(*) FROM settlement_items WHERE merchant_id = :m"), {"m": m}).scalar_one() == 1
    finally:
        db.close()


def test_authorisation_and_validation(client):
    assert run(client, who="USER_x").status_code == 403
    assert client.post("/api/v1/settlements/runs", json={"run_date": "not-a-date"}, headers={"X-User-Id": ADMIN}).status_code == 400
    assert client.get(f"/api/v1/settlements/runs/{uuid.uuid4()}", headers={"X-User-Id": ADMIN}).status_code == 404
    assert client.get(f"/api/v1/settlements/runs/{uuid.uuid4()}", headers={"X-User-Id": "USER_x"}).status_code == 403
    assert err_type(tx(client, "USER_x", "MERCHANT_SETTLEMENT", {"run_id": str(uuid.uuid4()), "merchant_id": "M", "currency": "INR"})) == "AUTHORISATION_ERROR"
