"""Phase 2 / Part C case study 1 q4: reconciliation of the ledger against an NPCI UPI settlement file (pass-based matching)."""

import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app.database import SessionLocal
from app.errors import ApiError
from app.services import upi_reconciliation as upi
from tests.integration.test_api_transactions import deposit_body, post, withdraw_body

READER = "ADMIN_test_reader"
NOW = datetime(2031, 6, 1, 12, 0, tzinfo=timezone.utc)


def line(rrn, amount, direction="IN", minutes=0, currency="INR"):
    return {"rrn": rrn, "amount": amount, "currency": currency, "direction": direction,
            "timestamp": (NOW + timedelta(minutes=minutes)).isoformat()}


def move(jid, amount, direction="IN", minutes=0, key=None, currency="INR", kind="CUSTOMER_DEPOSIT"):
    return {"journal_id": jid, "type": kind, "key": key or jid, "alt_key": jid, "currency": currency,
            "amount": Decimal(amount), "direction": direction, "posted_at": NOW + timedelta(minutes=minutes)}


def run(monkeypatch, moves, items, **kw):
    monkeypatch.setattr(upi, "_movements", lambda db, s, e: moves)
    return upi.reconcile(None, items, as_of=NOW + timedelta(days=kw.pop("age_days", 0)), **kw)


# ----------------------------------------------------------------- pass 1: key (real ledger, real API)

def test_pass1_matches_real_deposits_and_withdrawals_by_reference(client, wallet_factory):
    t0 = datetime.now(timezone.utc) - timedelta(seconds=2)
    w, u = wallet_factory(currency="INR", balance="0")
    ref = f"RRN{uuid.uuid4().hex[:12]}"
    r1 = post(client, u, deposit_body(w, "2500.50", bank_reference=ref))
    assert r1.status_code == 201
    r2 = post(client, u, withdraw_body(w, "100.00"))                         # reference = journal id (sent to the bank)
    assert r2.status_code == 201
    items = [{"rrn": ref, "amount": "2500.50", "currency": "INR", "direction": "IN", "timestamp": t0.isoformat()},
             {"rrn": r2.json()["journal_id"], "amount": "100.00", "currency": "INR", "direction": "OUT", "timestamp": t0.isoformat()}]
    db = SessionLocal()
    try:
        rep = upi.reconcile(db, items, start=t0)
    finally:
        db.rollback()
        db.close()
    mine = [m for m in rep["matches"] if m["rrn"] in {ref, r2.json()["journal_id"]}]
    assert [m["status"] for m in mine] == ["MATCHED", "MATCHED"] and all(m["pass"] == 1 for m in mine)


def test_pass1_reports_key_matches_with_a_differing_amount_direction_or_currency(monkeypatch):
    moves = [move("j1", "100", key="R1"), move("j2", "200", key="R2"), move("j3", "300", key="R3")]
    rep = run(monkeypatch, moves, [line("R1", "101"), line("R2", "200", "OUT"), line("R3", "300", currency="USD")])
    got = {m["rrn"]: m["status"] for m in rep["matches"]}
    assert got == {"R1": "KEY_MATCH_AMOUNT_MISMATCH", "R2": "KEY_MATCH_DIRECTION_MISMATCH", "R3": "KEY_MATCH_CURRENCY_MISMATCH"}
    assert rep["status"] == "DISCREPANCIES" and rep["exception_count"] == 3


# ----------------------------------------------------------------- pass 2: amount + direction within the window

def test_pass2_matches_without_a_shared_key_when_amount_direction_and_time_agree(monkeypatch):
    rep = run(monkeypatch, [move("j1", "750.25", minutes=3)], [line("NPCI-X1", "750.25", minutes=0)])
    assert rep["matches"][0]["status"] == "MATCHED_BY_WINDOW" and rep["matches"][0]["pass"] == 2
    assert rep["status"] == "RECONCILED"


def test_pass2_respects_the_window_and_the_direction(monkeypatch):
    rep = run(monkeypatch, [move("j1", "10", minutes=30)], [line("A", "10", minutes=0)], window_minutes=15)
    assert {e["status"] for e in rep["exceptions"]} == {"MISSING_IN_LEDGER", "MISSING_IN_EXTERNAL"}
    rep = run(monkeypatch, [move("j1", "10", direction="OUT", minutes=1)], [line("A", "10", direction="IN", minutes=0)])
    assert rep["matched"] == 0


def test_pass2_is_one_to_one_nearest_first_and_never_guesses_on_a_tie(monkeypatch):
    moves = [move("j1", "50", minutes=1), move("j2", "50", minutes=9)]
    rep = run(monkeypatch, moves, [line("A", "50", minutes=0), line("B", "50", minutes=10)])
    assert {m["rrn"]: m["journals"][0] for m in rep["matches"]} == {"A": "j1", "B": "j2"}      # nearest first, not first come
    tie = run(monkeypatch, [move("j1", "50", minutes=-5), move("j2", "50", minutes=5)], [line("A", "50", minutes=0)])
    assert tie["matches"] == [] and {e["status"] for e in tie["exceptions"]} == {"MISSING_IN_LEDGER", "MISSING_IN_EXTERNAL"}


# ----------------------------------------------------------------- pass 3: grouped settlement credits

def test_pass3_matches_one_external_line_to_a_group_of_internal_movements(monkeypatch):
    moves = [move("j1", "100", minutes=1), move("j2", "200", minutes=2), move("j3", "300", minutes=3), move("j4", "999", minutes=2)]
    rep = run(monkeypatch, moves, [line("BATCH-1", "600", minutes=2)])
    m = rep["matches"][0]
    assert m["status"] == "MATCHED_AS_GROUP" and m["pass"] == 3 and sorted(m["journals"]) == ["j1", "j2", "j3"]
    assert [e["journal_id"] for e in rep["exceptions"]] == ["j4"]                                  # the unrelated one remains


def test_a_strong_key_is_never_overridden_by_a_weaker_pass(monkeypatch):
    moves = [move("j1", "100", minutes=0, key="REAL"), move("j2", "100", minutes=0, key="OTHER")]
    rep = run(monkeypatch, moves, [line("REAL", "100", minutes=0)])
    assert rep["matches"][0]["journals"] == ["j1"] and rep["matches"][0]["pass"] == 1
    assert [e["journal_id"] for e in rep["exceptions"]] == ["j2"]


# ----------------------------------------------------------------- exceptions queue with ageing

def test_exceptions_are_aged_bucketed_and_ordered_oldest_first(monkeypatch):
    moves = [move("old", "11", minutes=-60 * 24 * 5), move("mid", "12", minutes=-60 * 24 * 2), move("new", "13", minutes=-60)]
    items = [line("X", "900", minutes=-60 * 24 * 4), line("X", "900", minutes=0)]               # second X is a duplicate rrn
    rep = run(monkeypatch, moves, items)
    ex = rep["exceptions"]
    buckets = {e.get("journal_id") or e["rrn"] + "/" + e["status"]: e.get("age_bucket") for e in ex}
    assert buckets["old"] == ">3d" and buckets["mid"] == "1-3d" and buckets["new"] == "<24h"
    assert buckets["X/MISSING_IN_LEDGER"] == ">3d"
    assert any(e["status"] == "DUPLICATE_EXTERNAL_REFERENCE" for e in ex)
    ages = [e["age_hours"] for e in ex if e.get("age_hours") is not None]
    assert ages == sorted(ages, reverse=True)


# ----------------------------------------------------------------- validation, endpoint, read-only

@pytest.mark.parametrize("bad", [
    [], "x", [{"amount": "1", "direction": "IN"}],                                  # empty / not a list / no rrn
    [{"rrn": "A", "amount": 10.5, "direction": "IN"}],                              # float amount
    [{"rrn": "A", "amount": "-1", "direction": "IN"}], [{"rrn": "A", "amount": "1", "direction": "SIDEWAYS"}],
    [{"rrn": "A", "amount": "1", "direction": "IN", "timestamp": "yesterday"}],
])
def test_settlement_file_validation(bad):
    with pytest.raises(ApiError) as exc:
        upi.parse_settlement_file(bad)
    assert exc.value.status == 422


def test_endpoint_is_admin_only_and_never_posts(client, wallet_factory):
    body = {"items": [line("NOPE-1", "1.00")], "window_minutes": 5}
    assert client.post("/api/v1/reports/reconciliation/upi", json=body, headers={"X-User-Id": "USER_x"}).status_code == 403
    from tests.p1_support import ledger_entry_count
    before = ledger_entry_count()
    r = client.post("/api/v1/reports/reconciliation/upi", json=body, headers={"X-User-Id": READER})
    assert r.status_code == 200 and r.json()["source"] == "NPCI_UPI"
    assert any(e["status"] == "MISSING_IN_LEDGER" for e in r.json()["exceptions"])
    assert ledger_entry_count() == before
