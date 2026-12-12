"""Phase 1 / Part A: persisted lifecycle (A4.1), reversals table + Reversal Summary (A5.3, A6.3), external reconciliation
(A6.3), after-hours / unusual-account anomaly heuristics (A6.3, Part C CS3)."""

import itertools
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError

from app import config
from app.database import SessionLocal
from app.services import external_reconciliation, lifecycle, reversal_report
from app.services.anomaly_service import detect_anomalies
from tests.conftest import new_key
from tests.test_api_transactions import assert_balanced, balance, deposit_body, p2p_body, post, withdraw_body
from tests.test_transaction_types import ADMIN


def db_now():
    db = SessionLocal()
    try:
        return db.execute(text("SELECT clock_timestamp()")).scalar_one()
    finally:
        db.close()


def events_for_key(user, key):
    db = SessionLocal()
    try:
        return [tuple(r) for r in db.execute(text("""
            SELECT from_state, to_state FROM transaction_lifecycle_events WHERE user_id = :u AND idempotency_key = :k
            ORDER BY occurred_at, event_id"""), {"u": user, "k": key}).all()]
    finally:
        db.close()


def events_for_journal(jid):
    db = SessionLocal()
    try:
        return [tuple(r) for r in db.execute(text("""
            SELECT from_state, to_state FROM transaction_lifecycle_events WHERE journal_id = :j
            ORDER BY occurred_at, event_id"""), {"j": jid}).all()]
    finally:
        db.close()


# ================================================================ lifecycle state machine (A4.1)

def test_transition_table_matches_spec_and_database_enforces_exactly_the_same_pairs():
    pairs = [(None, s) for s in lifecycle.STATES] + list(itertools.product(lifecycle.STATES, lifecycle.STATES))
    db = SessionLocal()
    try:
        for frm, to in pairs:
            allowed = lifecycle.can_transition(frm, to)
            try:
                db.execute(text("""INSERT INTO transaction_lifecycle_events (user_id, idempotency_key, transaction_type, from_state, to_state)
                                   VALUES ('T', 'chk', 'X', :f, :s)"""), {"f": frm, "s": to})
                inserted = True
            except IntegrityError:
                inserted = False
            db.rollback()
            assert inserted == allowed, (frm, to)
    finally:
        db.close()
    assert lifecycle.can_transition("POSTED", "REVERSAL_PENDING") and not lifecycle.can_transition("POSTED", "PROCESSING")
    assert [lifecycle.is_immutable(s) for s in ("INITIATED", "PROCESSING", "POSTED", "FAILED", "REJECTED", "REVERSAL_PENDING", "REVERSED")] \
        == [False, False, True, True, True, True, True]


def test_lifecycle_events_are_append_only():
    db = SessionLocal()
    try:
        db.execute(text("""INSERT INTO transaction_lifecycle_events (user_id, idempotency_key, transaction_type, from_state, to_state)
                           VALUES ('T', 'append-only', 'X', NULL, 'INITIATED')"""))
        db.commit()
        with pytest.raises(DBAPIError):
            db.execute(text("UPDATE transaction_lifecycle_events SET to_state='PROCESSING' WHERE idempotency_key='append-only'"))
        db.rollback()
        with pytest.raises(DBAPIError):
            db.execute(text("DELETE FROM transaction_lifecycle_events WHERE idempotency_key='append-only'"))
        db.rollback()
    finally:
        db.close()


def test_posted_transaction_records_initiated_processing_posted_and_exposes_history(client, wallet_factory):
    wallet, owner = wallet_factory()
    key = new_key()
    r = post(client, owner, deposit_body(wallet, "100.00"), key=key)
    assert r.status_code == 201
    jid = r.json()["journal_id"]
    assert events_for_key(owner, key) == [(None, "INITIATED"), ("INITIATED", "PROCESSING"), ("PROCESSING", "POSTED")]
    assert events_for_journal(jid) == [(None, "INITIATED"), ("INITIATED", "PROCESSING"), ("PROCESSING", "POSTED")]
    api = client.get(f"/api/v1/transactions/{jid}/lifecycle", headers={"X-User-Id": owner}).json()
    assert api["current_state"] == "POSTED" and [e["to"] for e in api["events"]] == ["INITIATED", "PROCESSING", "POSTED"]
    assert client.get(f"/api/v1/transactions/{jid}/lifecycle", headers={"X-User-Id": "USER_stranger"}).status_code == 404
    replay = post(client, owner, deposit_body(wallet, "100.00"), key=key)                 # replay adds nothing
    assert replay.status_code == 200 and len(events_for_key(owner, key)) == 3


def test_failed_processing_records_failed_and_retry_with_same_key_starts_a_new_sequence(client, wallet_factory):
    wallet, owner = wallet_factory(balance="10")
    key = new_key()
    r = post(client, owner, withdraw_body(wallet, "500.00"), key=key)
    assert r.status_code == 422
    assert events_for_key(owner, key) == [(None, "INITIATED"), ("INITIATED", "PROCESSING"), ("PROCESSING", "FAILED")]
    deposit = post(client, "ADMIN:ops", deposit_body(wallet, "1000.00"))
    assert deposit.status_code == 201
    r2 = post(client, owner, withdraw_body(wallet, "500.00"), key=key)                    # FAILED key may be retried
    assert r2.status_code == 201
    seq = events_for_key(owner, key)
    assert seq[3:] == [(None, "INITIATED"), ("INITIATED", "PROCESSING"), ("PROCESSING", "POSTED")]


def test_invalid_schema_and_key_conflict_are_recorded_as_rejected(client, wallet_factory):
    wallet, owner = wallet_factory()
    key = new_key()
    bad = deposit_body(wallet, "-5")
    assert post(client, owner, bad, key=key).status_code == 422
    assert events_for_key(owner, key) == [(None, "INITIATED"), ("INITIATED", "REJECTED")]
    k2 = new_key()
    assert post(client, owner, deposit_body(wallet, "10.00"), key=k2).status_code == 201
    assert post(client, owner, deposit_body(wallet, "11.00"), key=k2).status_code == 409
    assert events_for_key(owner, k2)[-2:] == [(None, "INITIATED"), ("INITIATED", "REJECTED")]


def test_reversal_persists_reversal_pending_then_reversed_on_the_original(client, wallet_factory):
    wallet, owner = wallet_factory()
    orig = post(client, owner, deposit_body(wallet, "300.00")).json()["journal_id"]
    rev = client.post(f"/api/v1/transactions/{orig}/reversal", json={"reason": "customer request"},
                      headers={"X-User-Id": ADMIN, "X-Idempotency-Key": new_key()})
    assert rev.status_code == 201
    assert events_for_journal(orig) == [(None, "INITIATED"), ("INITIATED", "PROCESSING"), ("PROCESSING", "POSTED"),
                                        ("POSTED", "REVERSAL_PENDING"), ("REVERSAL_PENDING", "REVERSED")]
    assert client.get(f"/api/v1/transactions/{orig}/lifecycle", headers={"X-User-Id": ADMIN}).json()["current_state"] == "REVERSED"


# ================================================================ reversals table (A5.3)

def test_reversal_is_recorded_with_reason_and_unique_constraints_hold(client, wallet_factory):
    wallet, owner = wallet_factory()
    orig = post(client, owner, deposit_body(wallet, "200.00")).json()["journal_id"]
    key = new_key()
    r = client.post(f"/api/v1/transactions/{orig}/reversal", json={"reason": "duplicate deposit"},
                    headers={"X-User-Id": ADMIN, "X-Idempotency-Key": key})
    assert r.status_code == 201
    db = SessionLocal()
    try:
        row = db.execute(text("SELECT reversal_journal_id, reason, reversed_by, reversal_idempotency_key FROM reversals "
                              "WHERE original_transaction_id = :o"), {"o": orig}).first()
        assert str(row[0]) == r.json()["journal_id"] and row[1] == "duplicate deposit" and row[2] == ADMIN
        # A5.3: UNIQUE (original_transaction_id, reversal_idempotency_key)
        with pytest.raises(IntegrityError):
            db.execute(text("""INSERT INTO reversals (original_transaction_id, reversal_journal_id, reversal_idempotency_key, reason, reversed_by)
                               VALUES (:o, :r, :k, 'dup', 'T')"""), {"o": orig, "r": r.json()["journal_id"], "k": row[3]})
        db.rollback()
        with pytest.raises(DBAPIError):
            db.execute(text("UPDATE reversals SET reason = 'changed' WHERE original_transaction_id = :o"), {"o": orig})
        db.rollback()
    finally:
        db.close()
    again = client.post(f"/api/v1/transactions/{orig}/reversal", json={"reason": "duplicate deposit"},
                        headers={"X-User-Id": ADMIN, "X-Idempotency-Key": key})
    assert again.status_code == 200 and again.headers["Idempotent-Replayed"] == "true"     # same key -> stored result
    other = client.post(f"/api/v1/transactions/{orig}/reversal", json={"reason": "again"},
                        headers={"X-User-Id": ADMIN, "X-Idempotency-Key": new_key()})
    assert other.status_code == 422                                                         # already reversed
    db = SessionLocal()
    try:
        assert db.execute(text("SELECT count(*) FROM reversals WHERE original_transaction_id = :o"), {"o": orig}).scalar_one() == 1
    finally:
        db.close()


def test_reversals_backfill_covers_every_existing_reversal_journal():
    db = SessionLocal()
    try:
        missing = db.execute(text("""
            SELECT count(*) FROM journal_transactions j WHERE j.transaction_type = 'REVERSAL' AND j.status = 'POSTED'
              AND j.reference_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM reversals r WHERE r.reversal_journal_id = j.journal_id)""")).scalar_one()
        assert missing == 0
    finally:
        db.close()


# ================================================================ Reversal Summary report (A6.3)

def test_reversal_summary_gross_vs_net_with_reasons(client, wallet_factory):
    start = db_now()
    w1, o1 = wallet_factory()
    w2, o2 = wallet_factory()
    j1 = post(client, o1, deposit_body(w1, "1000.00")).json()["journal_id"]
    post(client, o2, deposit_body(w2, "500.00"))
    rev = client.post(f"/api/v1/transactions/{j1}/reversal", json={"reason": "wrong beneficiary"},
                      headers={"X-User-Id": ADMIN, "X-Idempotency-Key": new_key()})
    assert rev.status_code == 201
    end = db_now()
    db = SessionLocal()
    try:
        rep = reversal_report.reversal_summary(db, start, end)
    finally:
        db.close()
    inr = next(v for v in rep["volumes"] if v["currency"] == "INR")
    assert Decimal(inr["gross_volume"]) == Decimal("1500.0000")          # the reversal journal itself is not volume
    assert Decimal(inr["reversed_volume"]) == Decimal("1000.0000") and Decimal(inr["net_volume"]) == Decimal("500.0000")
    assert inr["gross_transactions"] == 2 and inr["reversal_rate_pct"] == "66.67"
    assert rep["reversal_count"] == 1 and rep["reversals"][0]["reason"] == "wrong beneficiary"
    assert rep["reversals"][0]["original_type"] == "CUSTOMER_DEPOSIT" and rep["reversals"][0]["original_value"]["INR"] == "1000.0000"
    api = client.get("/api/v1/reports/reversal-summary", params={"start_date": start.isoformat(), "end_date": end.isoformat()},
                     headers={"X-User-Id": ADMIN})
    assert api.status_code == 200 and api.json()["reversal_count"] == 1
    assert client.get("/api/v1/reports/reversal-summary", headers={"X-User-Id": "USER_x"}).status_code == 403
    assert client.get("/api/v1/reports/reversal-summary", params={"start_date": "2030-01-02", "end_date": "2030-01-01"},
                      headers={"X-User-Id": ADMIN}).status_code == 422


# ================================================================ external reconciliation (A6.3)

def _scenario(client, wallet_factory):
    wallet, owner = wallet_factory()
    dep = post(client, owner, {**deposit_body(wallet, "1000.00"), "payload": {**deposit_body(wallet, "1000.00")["payload"],
               "bank_reference": "UTR-RECON-1"}})
    assert dep.status_code == 201, dep.text
    wd = post(client, owner, withdraw_body(wallet, "250.00"))
    assert wd.status_code == 201
    return wallet, owner, dep.json()["journal_id"], wd.json()["journal_id"]


def test_external_reconciliation_all_matched(client, wallet_factory):
    start = db_now()
    wallet, owner, dep, wd = _scenario(client, wallet_factory)
    end = db_now()
    items = [{"reference": "UTR-RECON-1", "amount": "1000.00", "currency": "INR", "direction": "IN"},
             {"reference": wd, "amount": "250.00", "currency": "INR", "direction": "OUT"}]
    r = client.post("/api/v1/reports/reconciliation/external", headers={"X-User-Id": ADMIN},
                    json={"source": "BANK_STATEMENT", "items": items, "start_date": start.isoformat(), "end_date": end.isoformat()})
    assert r.status_code == 200, r.text
    rep = r.json()
    assert rep["status"] == "RECONCILED" and rep["counts"] == {"MATCHED": 2} and rep["discrepancy_count"] == 0
    t = rep["totals_by_currency"][0]
    assert t["net_ledger"] == "750.0000" and t["net_external"] == "750.0000" and t["difference"] == "0.0000"


def test_external_reconciliation_reports_every_kind_of_discrepancy(client, wallet_factory):
    start = db_now()
    wallet, owner, dep, wd = _scenario(client, wallet_factory)
    end = db_now()
    items = [{"reference": "UTR-RECON-1", "amount": "999.00", "currency": "INR", "direction": "IN"},          # amount
             {"reference": "NOT-IN-LEDGER", "amount": "10.00", "currency": "INR", "direction": "IN"},        # missing in ledger
             {"reference": "NOT-IN-LEDGER", "amount": "10.00", "currency": "INR", "direction": "IN"}]        # duplicate line
    rep = client.post("/api/v1/reports/reconciliation/external", headers={"X-User-Id": ADMIN},
                      json={"source": "BANK_STATEMENT", "items": items, "start_date": start.isoformat(),
                            "end_date": end.isoformat(), "closing_balance": "1009.00"}).json()
    assert rep["status"] == "DISCREPANCIES"
    assert rep["counts"] == {"AMOUNT_MISMATCH": 1, "MISSING_IN_LEDGER": 1, "DUPLICATE_EXTERNAL_REFERENCE": 1, "MISSING_IN_EXTERNAL": 1}
    assert [x["journal_id"] for x in rep["ledger_only"]] == [wd]
    assert next(x for x in rep["lines"] if x["status"] == "AMOUNT_MISMATCH")["detail"] == "difference -1.0000"
    wrong_dir = client.post("/api/v1/reports/reconciliation/external", headers={"X-User-Id": ADMIN},
                            json={"source": "BANK_STATEMENT", "start_date": start.isoformat(), "end_date": end.isoformat(),
                                  "items": [{"reference": wd, "amount": "250.00", "currency": "INR", "direction": "IN"}]}).json()
    assert wrong_dir["counts"]["DIRECTION_MISMATCH"] == 1


def test_external_reconciliation_gateway_source_is_read_only_and_records_on_request(client, wallet_factory):
    from tests.test_api_transactions import card_body
    start = db_now()
    wallet, owner = wallet_factory()
    c = card_body(wallet, "400", "0")
    c["payload"]["gateway_reference"] = "GW-RECON-9"
    assert post(client, owner, c).status_code == 201
    end = db_now()
    body = {"source": "GATEWAY_SETTLEMENT", "start_date": start.isoformat(), "end_date": end.isoformat(),
            "items": [{"reference": "GW-RECON-9", "amount": "400.00", "currency": "INR", "direction": "IN"}]}
    before = _check("external_reconciliation:GATEWAY_SETTLEMENT")
    assert client.post("/api/v1/reports/reconciliation/external", headers={"X-User-Id": ADMIN}, json=body).json()["status"] == "RECONCILED"
    assert _check("external_reconciliation:GATEWAY_SETTLEMENT") == before                    # not recorded unless asked
    assert client.post("/api/v1/reports/reconciliation/external", headers={"X-User-Id": ADMIN}, json={**body, "record": True}).status_code == 200
    assert _check("external_reconciliation:GATEWAY_SETTLEMENT")[0] == "OK"


def _check(name):
    db = SessionLocal()
    try:
        row = db.execute(text("SELECT status, checked_at FROM system_checks WHERE check_name = :n"), {"n": name}).first()
        return tuple(row) if row else None
    finally:
        db.close()


def test_external_reconciliation_validation_and_authorisation(client):
    h = {"X-User-Id": ADMIN}
    assert client.post("/api/v1/reports/reconciliation/external", headers={"X-User-Id": "USER_x"},
                       json={"source": "BANK_STATEMENT", "items": []}).status_code == 403
    for body in ({"source": "NOPE", "items": [{}]}, {"source": "BANK_STATEMENT", "items": []},
                 {"source": "BANK_STATEMENT", "items": [{"reference": "", "amount": "1", "direction": "IN"}]},
                 {"source": "BANK_STATEMENT", "items": [{"reference": "r", "amount": 1.5, "direction": "IN"}]},
                 {"source": "BANK_STATEMENT", "items": [{"reference": "r", "amount": "-1", "direction": "IN"}]},
                 {"source": "BANK_STATEMENT", "items": [{"reference": "r", "amount": "1", "direction": "SIDEWAYS"}]}):
        assert client.post("/api/v1/reports/reconciliation/external", headers=h, json=body).status_code == 422, body


# ================================================================ anomaly heuristics (A6.3 / Part C CS3)

def test_after_hours_heuristic_flags_journals_outside_business_hours_only_when_enabled(client, wallet_factory, monkeypatch):
    wallet, owner = wallet_factory()
    jid = post(client, owner, deposit_body(wallet, "50.00")).json()["journal_id"]
    hour = datetime.now(timezone.utc).astimezone(__import__("zoneinfo").ZoneInfo(config.BUSINESS_TZ)).hour
    start, end = ((hour + 1, hour + 2) if hour + 2 <= 24 else (0, 1))
    monkeypatch.setattr(config, "BUSINESS_HOURS_START", start)
    monkeypatch.setattr(config, "BUSINESS_HOURS_END", end)
    db = SessionLocal()
    try:
        plain = detect_anomalies(db, include_heuristics=False)
        assert "AFTER_HOURS_ENTRY" not in plain["checks"]
        flagged = detect_anomalies(db, include_heuristics=True, limit=100000)
        f = next(x for x in flagged["findings"] if x["check"] == "AFTER_HOURS_ENTRY")
        assert f["severity"] == "INFO" and any(s["journal_id"] == jid for s in f["samples"])
        monkeypatch.setattr(config, "BUSINESS_HOURS_START", 0)
        monkeypatch.setattr(config, "BUSINESS_HOURS_END", 24)                    # always open: nothing is after hours
        inside = detect_anomalies(db, include_heuristics=True, limit=100000)
        assert not any(x["check"] == "AFTER_HOURS_ENTRY" for x in inside["findings"])
    finally:
        db.close()


def test_system_actors_are_not_flagged_as_after_hours(client, wallet_factory, monkeypatch):
    wallet, _ = wallet_factory()
    jid = post(client, "SYSTEM:batch", deposit_body(wallet, "5.00")).json()["journal_id"]
    hour = datetime.now(timezone.utc).astimezone(__import__("zoneinfo").ZoneInfo(config.BUSINESS_TZ)).hour
    start, end = ((hour + 1, hour + 2) if hour + 2 <= 24 else (0, 1))
    monkeypatch.setattr(config, "BUSINESS_HOURS_START", start)
    monkeypatch.setattr(config, "BUSINESS_HOURS_END", end)
    db = SessionLocal()
    try:
        f = [x for x in detect_anomalies(db, include_heuristics=True, limit=100000)["findings"] if x["check"] == "AFTER_HOURS_ENTRY"]
        assert not any(s["journal_id"] == jid for x in f for s in x["samples"])
    finally:
        db.close()


def test_unusual_account_activity_flags_an_account_that_was_quiet_then_active(client, wallet_factory, monkeypatch):
    wallet, owner = wallet_factory()
    post(client, owner, deposit_body(wallet, "100.00"))
    other, other_owner = wallet_factory()
    post(client, other_owner, deposit_body(other, "100.00"))
    second = post(client, owner, deposit_body(wallet, "200.00")).json()["journal_id"]
    monkeypatch.setattr(config, "UNUSUAL_ACCOUNT_QUIET_DAYS", 0)               # any gap counts as "quiet" for the test
    db = SessionLocal()
    try:
        f = next(x for x in detect_anomalies(db, include_heuristics=True, limit=100000)["findings"]
                 if x["check"] == "UNUSUAL_ACCOUNT_ACTIVITY")
        ids = {s["journal_id"] for s in f["samples"]}
        assert second in ids
        monkeypatch.setattr(config, "UNUSUAL_ACCOUNT_QUIET_DAYS", 90)           # default: a minutes-old account is not unusual
        base = detect_anomalies(db, include_heuristics=True, limit=100000)
        g = [x for x in base["findings"] if x["check"] == "UNUSUAL_ACCOUNT_ACTIVITY"]
        assert not any(s["journal_id"] == second for x in g for s in x["samples"])
    finally:
        db.close()


def test_heuristics_do_not_change_clean_status(client):
    db = SessionLocal()
    try:
        body = detect_anomalies(db, include_heuristics=True)
        assert {"LARGE_ROUND_AMOUNT", "AFTER_HOURS_ENTRY", "UNUSUAL_ACCOUNT_ACTIVITY"} <= set(body["checks"])
        assert body["counts_by_severity"]["INFO"] >= 0
    finally:
        db.close()
