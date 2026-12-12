"""Phase 1 / Part A3.3: realised FX gain/loss created automatically on conversion, and the nightly unrealised revaluation POSTING job."""

import random
from datetime import date, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import text

from app import config
from app.database import SessionLocal
from app.services import fx_realised, scheduled_jobs as jobs, scheduler_service as svc
from app.services import transaction_executor as ex
from tests.test_api_transactions import assert_balanced, balance, deposit_body, post
from tests.test_fx import convert, put_rate
from tests.test_transaction_types import ADMIN, tx

D = Decimal


def conv(jid, src, tgt, source_amount, gross):
    return {"journal_id": jid, "src": src, "tgt": tgt, "source_amount": D(source_amount), "gross_target_amount": D(gross)}


# ------------------------------------------------------------------ the method (pure)

def test_weighted_average_cost_loss_gain_and_position_building():
    h = [conv("a", "INR", "USD", "8000", "100"),            # buy 100 USD for INR 8,000 (80.00)
         conv("b", "INR", "USD", "8400", "100"),            # buy 100 USD for INR 8,400 (84.00): average cost 82.00
         conv("c", "USD", "INR", "50", "4250"),             # sell 50 USD at 85.00 -> paid out INR 4,250 against cost 4,100
         conv("d", "USD", "INR", "50", "4000")]             # sell 50 USD at 80.00 -> cost 4,100, paid 4,000
    assert fx_realised.realised_for(h, "a", "USD") is None and fx_realised.realised_for(h, "b", "USD") is None   # position building
    c = fx_realised.realised_for(h, "c", "USD")
    assert (c["avg_cost"], c["cost_removed"], c["proceeds"], c["result"]) == (D("82"), D("4100.0000"), D("4250"), D("150.0000"))   # loss
    d = fx_realised.realised_for(h, "d", "USD")
    assert d["result"] == D("-100.0000")                                                                    # gain (negative = gain)
    assert fx_realised.realised_for(h, "x", "USD") is None


def test_selling_more_than_held_realises_only_against_the_units_held():
    h = [conv("a", "INR", "USD", "8000", "100"), conv("b", "USD", "INR", "150", "12600")]
    r = fx_realised.realised_for(h, "b", "USD")
    assert r["cost_removed"] == D("8000.0000") and r["result"] == D("4600.0000")


# ------------------------------------------------------------------ automatic follow-on journal

def _followon(journal_id):
    db = SessionLocal()
    try:
        rows = db.execute(text("""SELECT j.journal_id FROM journal_transactions j WHERE j.transaction_type = 'FX_REALISED_PL'
                                  AND j.reference_id = :c AND j.status = 'POSTED'"""), {"c": journal_id}).all()
        return [str(r[0]) for r in rows]
    finally:
        db.close()


def _independent_replay(db, currency, journal_id):
    """The same weighted-average method, written separately from the production code (cross-check)."""
    rows = db.execute(text("""
        SELECT c.journal_id, trim(c.source_currency), trim(c.target_currency), c.source_amount, c.gross_target_amount
        FROM fx_conversions c JOIN journal_transactions j USING (journal_id)
        WHERE j.status = 'POSTED' AND (trim(c.source_currency) = :c OR trim(c.target_currency) = :c)
          AND NOT EXISTS (SELECT 1 FROM journal_transactions r WHERE r.transaction_type = 'REVERSAL' AND r.status = 'POSTED' AND r.reference_id = c.journal_id)
        ORDER BY (SELECT min(chain_position) FROM ledger_entries WHERE journal_id = c.journal_id)"""), {"c": currency}).all()
    units = cost = D(0)
    for jid, s, t, a, g in rows:
        if t == currency:
            units += D(g); cost += D(a)
        else:
            avg = cost / units if units > 0 else D(0)
            removed = min(D(a), units) * avg if units > 0 else D(0)
            if str(jid) == str(journal_id):
                return (D(g) - removed.quantize(D("0.0001"))) if removed else D(0)
            units -= min(D(a), units) if units > 0 else D(0); cost -= removed
    return None


def test_conversion_creates_the_realised_journal_automatically_with_the_right_accounts(client, wallet_factory):
    inr, owner = wallet_factory(balance="1000000")
    usd, _ = wallet_factory(owner=owner, currency="USD")
    assert put_rate(client, "USD", "INR", "80.00").status_code == 201
    buy = convert(client, owner, inr, usd, "40000")                              # INR 40,000 -> USD (position built; nothing realised)
    assert buy.status_code == 201 and _followon(buy.json()["journal_id"]) == []
    assert put_rate(client, "USD", "INR", "90.00").status_code == 201
    usd_balance = balance(client, usd)
    sell = convert(client, owner, usd, inr, str(usd_balance))                    # sell it all back at 90: realised result on the position
    assert sell.status_code == 201, sell.text
    followon = _followon(sell.json()["journal_id"])
    assert len(followon) == 1
    db = SessionLocal()
    try:
        expected = _independent_replay(db, "USD", sell.json()["journal_id"])
        assert expected != 0
        j = client.get(f"/api/v1/transactions/{followon[0]}", headers={"X-User-Id": ADMIN}).json()
        assert_balanced(j)
        amounts = {e["narrative"]: (e["entry_type"], D(e["amount"])) for e in j["entries"]}
        if expected > 0:                                                         # loss: Dr 5010 / Cr 1050
            assert amounts["Realised FX loss"] == ("DEBIT", expected.quantize(D("0.0001")))
            assert amounts["FX holding adjusted to cost (realised loss)"][0] == "CREDIT"
        else:                                                                    # gain: Dr 1050 / Cr 4003
            assert amounts["Realised FX gain"] == ("CREDIT", (-expected).quantize(D("0.0001")))
            assert amounts["FX holding adjusted to cost (realised gain)"][0] == "DEBIT"
        meta = db.execute(text("SELECT metadata FROM ledger_entries WHERE journal_id = :j LIMIT 1"), {"j": followon[0]}).scalar_one()
        assert meta["conversion_journal_id"] == sell.json()["journal_id"] and meta["foreign_currency"] == "USD"
    finally:
        db.close()
    # exactly once: the same conversion cannot be realised again, by key or by backfill
    assert fx_realised.post_realised_pl(sell.json()["journal_id"])["journal_id"] == followon[0]
    assert _followon(sell.json()["journal_id"]) == followon


def test_backfill_books_a_missing_realised_journal_exactly_once(client, wallet_factory, monkeypatch):
    inr, owner = wallet_factory(balance="1000000")
    usd, _ = wallet_factory(owner=owner, currency="USD")
    put_rate(client, "USD", "INR", "80.00")
    convert(client, owner, inr, usd, "16000")
    put_rate(client, "USD", "INR", "88.00")
    monkeypatch.setattr(ex, "_book_realised_fx", lambda jid: None)                # simulate a crash right after the conversion
    sell = convert(client, owner, usd, inr, str(balance(client, usd)))
    monkeypatch.undo()
    jid = sell.json()["journal_id"]
    assert _followon(jid) == []
    assert fx_realised.backfill_missing() >= 1
    assert len(_followon(jid)) == 1
    before = len(_followon(jid))
    fx_realised.backfill_missing()
    assert len(_followon(jid)) == before == 1


def test_realised_handler_requires_a_privileged_actor_and_a_reducing_conversion(client, wallet_factory):
    inr, owner = wallet_factory(balance="1000000")
    usd, _ = wallet_factory(owner=owner, currency="USD")
    put_rate(client, "USD", "INR", "80.00")
    buy = convert(client, owner, inr, usd, "8000").json()["journal_id"]
    assert tx(client, owner, "FX_REALISED_PL", {"conversion_journal_id": buy}).status_code == 403
    r = tx(client, ADMIN, "FX_REALISED_PL", {"conversion_journal_id": buy})
    assert r.status_code == 422 and r.json()["error"]["type"] == "NOTHING_TO_REALISE"


# ------------------------------------------------------------------ nightly unrealised revaluation POSTING job

def test_nightly_revaluation_job_posts_journal_entries_exactly_once_per_date(client, wallet_factory):
    assert jobs.FX_POST_JOB in svc.REGISTRY and svc.REGISTRY[jobs.FX_POST_JOB].mode == "LIVE"
    assert svc.REGISTRY[jobs.FX_POST_JOB].default_time == "23:45"
    inr, owner = wallet_factory(balance="1000000")
    usd, _ = wallet_factory(owner=owner, currency="USD")
    put_rate(client, "USD", "INR", "80.00")
    assert convert(client, owner, inr, usd, "40000").status_code == 201            # an open foreign position
    put_rate(client, "USD", "INR", f"{random.randint(95, 140)}.37")                # the rate moves: unrealised movement exists
    d = date(2001, 1, 1) + timedelta(days=random.randint(0, 5000))
    out = svc.run_job(jobs.FX_POST_JOB, d, jobs.fx_revaluation_posting, mode="LIVE")
    assert out.status == "SUCCEEDED", out
    assert out.result["posted"] is True
    jid = out.result["journal_id"]
    db = SessionLocal()
    try:
        row = db.execute(text("SELECT transaction_type, status FROM journal_transactions WHERE journal_id = :j"), {"j": jid}).first()
        assert tuple(row) == ("FX_REVALUATION", "POSTED")
        names = {r[0] for r in db.execute(text("SELECT narrative FROM ledger_entries WHERE journal_id = :j"), {"j": jid}).all()}
        assert names & {"Unrealised FX gain", "Unrealised FX loss"}
        assert db.execute(text("SELECT mode FROM job_runs WHERE job_name = :n AND run_date = :d"), {"n": jobs.FX_POST_JOB, "d": d}).scalar_one() == "LIVE"
        before = db.execute(text("SELECT count(*) FROM journal_transactions WHERE transaction_type = 'FX_REVALUATION'")).scalar_one()
    finally:
        db.close()
    again = jobs.fx_revaluation_posting(None, type("C", (), {"run_date": d})())      # same date again: idempotent, nothing new
    db = SessionLocal()
    try:
        assert db.execute(text("SELECT count(*) FROM journal_transactions WHERE transaction_type = 'FX_REVALUATION'")).scalar_one() == before
    finally:
        db.close()
    assert again["posted"] is True and again["journal_id"] == jid
