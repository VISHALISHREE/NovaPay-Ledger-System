"""Part C case study 3 q2: signed third-party balance confirmations, forged-confirmation rejection, maker-checker."""
import json
import uuid
from decimal import Decimal

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from src import config
from src.database import SessionLocal
from src.services import balance_confirmations as bc

KEYS = {"TRUSTEE_BANK_A": {"k1": "s3cret-a1"}, "TRUSTEE_BANK_B": {"k1": "s3cret-b1"}}


@pytest.fixture(autouse=True)
def pinned_keys(monkeypatch):
    monkeypatch.setattr(config, "CONFIRMATION_KEYS_JSON", json.dumps(KEYS))
    monkeypatch.setattr(config, "CONFIRMATION_LARGE_THRESHOLD", Decimal("1000000"))


def _acct(currency="INR"):
    """A fresh system account so ledger balance is exactly known (zero)."""
    db = SessionLocal()
    try:
        n = f"SYS-CONF-{uuid.uuid4().hex[:8]}"
        cat = db.execute(text("SELECT id FROM account_catalog WHERE account_code = '1010'")).scalar_one()
        db.execute(text("INSERT INTO financial_accounts (account_number, catalog_id, owner_reference, currency, status) "
                        "VALUES (:n,:c,'NOVAPAY_SYSTEM',:cur,'ACTIVE')"), {"n": n, "c": cat, "cur": currency})
        db.commit()
        return n
    finally:
        db.close()


def _body(acct, balance="0.0000", custodian="TRUSTEE_BANK_A", key_id="k1", secret="s3cret-a1", cur="INR", asof="2026-12-12"):
    msg = bc.canonical_message(custodian, key_id, acct, cur, balance, asof)
    return {"custodian": custodian, "key_id": key_id, "account_number": acct, "currency": cur,
            "confirmed_balance": balance, "as_of_date": asof, "signature": bc.sign(secret, msg)}


def H(u):
    return {"X-User-Id": u}


def test_valid_matching_confirmation_is_accepted(client):
    a = _acct()
    r = client.post("/api/v1/confirmations", json=_body(a), headers=H("ADMIN_maker"))
    assert r.status_code == 201, r.text
    j = r.json()
    assert j["outcome"] == "MATCHED" and j["status"] == "ACCEPTED" and j["difference"] == "0.0000"
    assert j["ledger_balance"] == "0.0000" and j["requires_two_approvals"] is False


def test_forged_signature_is_stored_as_rejected_and_alerts(client):
    a = _acct()
    b = _body(a, "5.0000")
    b["signature"] = "0" * 64
    r = client.post("/api/v1/confirmations", json=b, headers=H("ADMIN_maker"))
    assert r.status_code == 201
    j = r.json()
    assert j["status"] == "REJECTED" and j["outcome"] == "REJECTED_SIGNATURE" and j["ledger_balance"] is None
    db = SessionLocal()
    try:
        assert db.execute(text("SELECT count(*) FROM ops_alerts WHERE dedupe_key = 'confirmation-forgery-TRUSTEE_BANK_A-k1' "
                               "AND status = 'OPEN'")).scalar() == 1
    finally:
        db.close()


def test_altered_amount_after_signing_is_rejected(client):
    a = _acct()
    b = _body(a, "100.0000")
    b["confirmed_balance"] = "1000000.0000"          # attacker inflates the signed amount
    assert client.post("/api/v1/confirmations", json=b, headers=H("ADMIN_maker")).json()["status"] == "REJECTED"


@pytest.mark.parametrize("custodian,key_id", [("UNKNOWN_BANK", "k1"), ("TRUSTEE_BANK_A", "k9")])
def test_unknown_custodian_or_key_rejected(client, custodian, key_id):
    a = _acct()
    b = _body(a, custodian=custodian, key_id=key_id)
    j = client.post("/api/v1/confirmations", json=b, headers=H("ADMIN_maker")).json()
    assert j["status"] == "REJECTED" and "unknown" in j["reject_reason"]


def test_key_of_another_custodian_cannot_sign(client):
    a = _acct()
    b = _body(a, custodian="TRUSTEE_BANK_A", secret="s3cret-b1")
    assert client.post("/api/v1/confirmations", json=b, headers=H("ADMIN_maker")).json()["status"] == "REJECTED"


def test_discrepancy_opens_critical_alert(client):
    a = _acct()
    j = client.post("/api/v1/confirmations", json=_body(a, "250.0000"), headers=H("ADMIN_maker")).json()
    assert j["outcome"] == "DISCREPANCY" and j["status"] == "DISCREPANCY" and j["difference"] == "250.0000"
    db = SessionLocal()
    try:
        row = db.execute(text("SELECT severity FROM ops_alerts WHERE dedupe_key = :k AND status = 'OPEN'"),
                         {"k": f"confirmation-discrepancy-{a}-2026-12-12"}).first()
        assert row and row[0] == "CRITICAL"
    finally:
        db.close()


def test_replay_of_verified_document_is_refused(client):
    a = _acct()
    b = _body(a)
    assert client.post("/api/v1/confirmations", json=b, headers=H("ADMIN_maker")).status_code == 201
    r = client.post("/api/v1/confirmations", json=b, headers=H("ADMIN_other"))
    assert r.status_code == 409


def test_large_balance_needs_two_distinct_approvers_not_the_submitter(client, monkeypatch):
    a = _acct()
    monkeypatch.setattr(config, "CONFIRMATION_LARGE_THRESHOLD", Decimal("0"))
    j = client.post("/api/v1/confirmations", json=_body(a), headers=H("ADMIN_maker")).json()
    cid = j["confirmation_id"]
    assert j["requires_two_approvals"] is True and j["status"] == "PENDING_APPROVAL"
    # maker cannot approve own submission
    assert client.post(f"/api/v1/confirmations/{cid}/reviews", json={"decision": "APPROVE"}, headers=H("ADMIN_maker")).status_code == 403
    r1 = client.post(f"/api/v1/confirmations/{cid}/reviews", json={"decision": "APPROVE"}, headers=H("ADMIN_c1"))
    assert r1.status_code == 201 and r1.json()["status"] == "PENDING_APPROVAL"
    # same reviewer twice does not count twice
    assert client.post(f"/api/v1/confirmations/{cid}/reviews", json={"decision": "APPROVE"}, headers=H("ADMIN_c1")).status_code == 409
    r2 = client.post(f"/api/v1/confirmations/{cid}/reviews", json={"decision": "APPROVE"}, headers=H("ADMIN_c2"))
    assert r2.json()["status"] == "ACCEPTED"


def test_single_rejection_rejects(client, monkeypatch):
    monkeypatch.setattr(config, "CONFIRMATION_LARGE_THRESHOLD", Decimal("0"))
    cid = client.post("/api/v1/confirmations", json=_body(_acct()), headers=H("ADMIN_maker")).json()["confirmation_id"]
    r = client.post(f"/api/v1/confirmations/{cid}/reviews", json={"decision": "REJECT", "note": "no docs"}, headers=H("ADMIN_c1"))
    assert r.json()["status"] == "REJECTED"


def test_rejected_forgery_cannot_be_reviewed_into_acceptance(client):
    b = _body(_acct())
    b["signature"] = "f" * 64
    cid = client.post("/api/v1/confirmations", json=b, headers=H("ADMIN_maker")).json()["confirmation_id"]
    assert client.post(f"/api/v1/confirmations/{cid}/reviews", json={"decision": "APPROVE"}, headers=H("ADMIN_c1")).status_code == 422


def test_non_admin_cannot_submit_or_read(client):
    a = _acct()
    assert client.post("/api/v1/confirmations", json=_body(a), headers=H("USER_x")).status_code == 403
    cid = client.post("/api/v1/confirmations", json=_body(a), headers=H("ADMIN_maker")).json()["confirmation_id"]
    assert client.get(f"/api/v1/confirmations/{cid}", headers=H("USER_x")).status_code == 403
    assert client.get(f"/api/v1/confirmations/{cid}", headers=H("ADMIN_maker")).json()["confirmation_id"] == cid


def test_customer_accounts_and_currency_mismatch_refused(client, wallet_factory):
    wid, _ = wallet_factory()
    db = SessionLocal()
    try:
        num = db.execute(text("SELECT account_number FROM financial_accounts WHERE id = :i"), {"i": wid}).scalar()
    finally:
        db.close()
    assert client.post("/api/v1/confirmations", json=_body(num), headers=H("ADMIN_maker")).status_code == 404
    a = _acct()
    assert client.post("/api/v1/confirmations", json=_body(a, cur="USD"), headers=H("ADMIN_maker")).status_code == 400


def test_confirmation_tables_are_append_only_and_ledger_untouched(client):
    db = SessionLocal()
    try:
        before = db.execute(text("SELECT count(*), max(chain_position) FROM ledger_entries")).one()
    finally:
        db.close()
    cid = client.post("/api/v1/confirmations", json=_body(_acct()), headers=H("ADMIN_maker")).json()["confirmation_id"]
    db = SessionLocal()
    try:
        for stmt in ("UPDATE balance_confirmations SET confirmed_balance = 1 WHERE confirmation_id = :c",
                     "DELETE FROM balance_confirmations WHERE confirmation_id = :c"):
            with pytest.raises(DBAPIError):
                db.execute(text(stmt), {"c": cid})
            db.rollback()
        assert tuple(db.execute(text("SELECT count(*), max(chain_position) FROM ledger_entries")).one()) == tuple(before)
    finally:
        db.close()
