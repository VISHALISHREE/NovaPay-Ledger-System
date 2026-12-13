"""Stage 2: trial balance, snapshots, reconciliation, randomized load."""

import random
from decimal import Decimal

import pytest

from src.database import SessionLocal
from src.errors import ApiError
from src.services.trial_balance_service import (
    generate_trial_balance, reconcile_snapshots,
)
from src.services.transaction_executor import process_transaction
from tests.conftest import new_key
from tests.integration.test_api_transactions import (
    card_body, deposit_body, p2p_body, post, withdraw_body,
)


def test_trial_balance_endpoint_shape_and_balance(client, wallet_factory):
    wallet, owner = wallet_factory()
    post(client, owner, deposit_body(wallet, "123.45"))
    r = client.get("/api/v1/trial-balance", headers={"X-User-Id": "ADMIN_test_reader"})
    assert r.status_code == 200
    body = r.json()
    assert body["balanced"] is True and body["source"] == "balance_snapshots"
    inr = next(c for c in body["totals_by_currency"] if c["currency"] == "INR")
    assert inr["difference"] == "0.0000"
    codes = {(a["account_code"], a["currency"]) for a in body["accounts"]}
    assert ("1001", "INR") in codes and ("2001", "INR") in codes
    # every account of the Chart of Accounts appears, even with no activity
    assert ("4020", "INR") in codes


def test_snapshot_and_ledger_trial_balance_agree(client, wallet_factory):
    wallet, owner = wallet_factory(balance="500")
    post(client, owner, withdraw_body(wallet, "120"))
    db = SessionLocal()
    try:
        snap = generate_trial_balance(db)
        ledger = generate_trial_balance(db, as_of=__import__("datetime").datetime.now(
            __import__("datetime").timezone.utc))
        assert snap["accounts"] == ledger["accounts"]
        assert snap["totals_by_currency"] == ledger["totals_by_currency"]
    finally:
        db.close()


def test_as_of_date_filters_history(client, wallet_factory):
    wallet, owner = wallet_factory()
    post(client, owner, deposit_body(wallet, "100"))
    old = client.get("/api/v1/trial-balance", params={"as_of_date": "2000-01-01"}, headers={"X-User-Id": "ADMIN_test_reader"})
    assert old.status_code == 200
    assert all(a["total_debits"] == "0.0000" for a in old.json()["accounts"])
    assert old.json()["balanced"] is True
    assert client.get("/api/v1/trial-balance",
                      params={"as_of_date": "garbage"}, headers={"X-User-Id": "ADMIN_test_reader"}).status_code == 400


def test_reconciliation_endpoint_is_clean(client, wallet_factory):
    wallet, owner = wallet_factory(balance="50")
    post(client, owner, withdraw_body(wallet, "5"))
    r = client.get("/api/v1/trial-balance/reconciliation", headers={"X-User-Id": "ADMIN_test_reader"})
    assert r.status_code == 200
    assert r.json()["status"] == "OK", r.json()["snapshot_mismatches"]


def test_reconciliation_detects_a_corrupted_snapshot(wallet_factory):
    wallet, _ = wallet_factory(balance="10")
    db = SessionLocal()
    try:
        from sqlalchemy import text
        db.execute(text("UPDATE balance_snapshots SET total_debits = total_debits + 1 "
                        "WHERE account_id = :a"), {"a": wallet})
        db.flush()
        result = reconcile_snapshots(db)
        assert result["status"] == "DISCREPANCY"
        assert [m["account_id"] for m in result["snapshot_mismatches"]] == [wallet]
        db.rollback()          # leave the real snapshot untouched
    finally:
        db.close()


def test_failed_posting_leaves_no_snapshot_trace(client, wallet_factory):
    wallet, owner = wallet_factory(balance="10")
    r = post(client, owner, withdraw_body(wallet, "999"))
    assert r.status_code == 422
    assert client.get("/api/v1/trial-balance/reconciliation", headers={"X-User-Id": "ADMIN_test_reader"}).json()["status"] == "OK"


@pytest.mark.parametrize("seed", [1, 2])
def test_trial_balance_after_150_random_transactions(wallet_factory, seed):
    """Spec Day 4: types 1-4, trial balance must balance exactly."""

    rng = random.Random(seed)
    wallets = [wallet_factory(balance="2000") for _ in range(6)]
    posted = failed = 0

    for _ in range(150):
        kind = rng.choice(["deposit", "card", "withdraw", "p2p", "p2p"])
        acct, owner = rng.choice(wallets)
        amount = f"{rng.randint(1, 900)}.{rng.randint(0, 99):02d}"

        if kind == "deposit":
            body = deposit_body(acct, amount)
        elif kind == "card":
            body = card_body(acct, amount, fee=str(Decimal(amount) / 50 // Decimal("0.01") / 100))
        elif kind == "withdraw":
            body = withdraw_body(acct, amount)
        else:
            other, _ = rng.choice([w for w in wallets if w[0] != acct])
            body = p2p_body(acct, other, amount)

        try:
            process_transaction(owner, new_key(), body)
            posted += 1
        except ApiError:
            failed += 1

    assert posted >= 100, (posted, failed)

    db = SessionLocal()
    try:
        tb = generate_trial_balance(db)
        assert tb["balanced"] is True
        assert all(c["difference"] == "0.0000" for c in tb["totals_by_currency"])
        assert reconcile_snapshots(db)["status"] == "OK"
    finally:
        db.close()
