"""Stage 8 stress tests (full HTTP stack, real thread concurrency).

Every scenario ends with the same battery: no 5xx, full hash-chain verification,
balanced trial balance, clean reconciliation, balance sheet A = L + E, anomaly
report clean, and the ADR-006 invariant (2001 liability == customer wallets,
per currency). Timings are printed (run with -s) and, when NOVAPAY_STRESS_REPORT
is set, appended to that JSON-lines file.
"""

import json
import os
import random
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from decimal import Decimal

import pytest
from sqlalchemy import text

from app.database import SessionLocal
from app.services.anomaly_service import detect_anomalies
from app.services.audit_service import verify_chain
from app.services.report_service import balance_sheet
from app.services.trial_balance_service import generate_trial_balance, reconcile_snapshots
from tests.conftest import new_key
from tests.integration.test_api_transactions import (
    balance, card_body, deposit_body, p2p_body, post, withdraw_body)
from tests.integration.test_fx import put_rate
from tests.integration.test_transaction_types import ADMIN, make_campaign, qr, tx

A = {"X-User-Id": ADMIN}
D = Decimal


def record(name, **data):
    line = {"scenario": name, "at": datetime.now(timezone.utc).isoformat(), **data}
    print("STRESS", json.dumps(line))
    path = os.getenv("NOVAPAY_STRESS_REPORT")
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(line) + "\n")


def integrity_battery():
    """Everything that must still hold after a stress run."""
    db = SessionLocal()
    try:
        t0 = time.perf_counter()
        chain = verify_chain(db)
        assert chain["status"] == "VERIFIED", chain["errors"][:5]
        assert chain["verified_entries"] == chain["ledger_total_entries"]
        tb = generate_trial_balance(db)
        assert tb["balanced"] is True
        assert all(c["difference"] == "0.0000" for c in tb["totals_by_currency"])
        rec = reconcile_snapshots(db)
        assert rec["status"] == "OK", rec["snapshot_mismatches"][:3]
        bs = balance_sheet(db)
        assert bs["balanced"] is True
        an = detect_anomalies(db)
        assert an["status"] == "CLEAN", [f["check"] for f in an["findings"]]
        for cur, liab_no in (("INR", "SYS-2001"), ("USD", "SYS-2001-USD")):
            liability = db.execute(text("""
                SELECT COALESCE(SUM(CASE WHEN l.entry_type='CREDIT' THEN l.amount ELSE -l.amount END),0)
                FROM ledger_entries l JOIN financial_accounts a ON a.id=l.account_id
                WHERE a.account_number=:n"""), {"n": liab_no}).scalar_one()
            wallets = db.execute(text("""
                SELECT COALESCE(SUM(CASE WHEN l.entry_type='DEBIT' THEN l.amount ELSE -l.amount END),0)
                FROM ledger_entries l JOIN financial_accounts a ON a.id=l.account_id
                JOIN account_catalog c ON c.id=a.catalog_id
                WHERE c.account_code IN ('1001','1002','1003') AND a.currency=:c
                  AND a.owner_reference <> 'NOVAPAY_SYSTEM'"""), {"c": cur}).scalar_one()
            assert liability == wallets, (cur, liability, wallets)
        negative = db.execute(text("""
            SELECT COUNT(*) FROM (
              SELECT l.account_id FROM ledger_entries l
              JOIN financial_accounts a ON a.id=l.account_id
              JOIN account_catalog c ON c.id=a.catalog_id
              WHERE c.account_code IN ('1001','1002','1003') AND a.owner_reference <> 'NOVAPAY_SYSTEM'
              GROUP BY l.account_id
              HAVING SUM(CASE WHEN l.entry_type='DEBIT' THEN l.amount ELSE -l.amount END) < 0) n""")).scalar_one()
        assert negative == 0, "a customer wallet went negative"
        return {"entries_verified": chain["verified_entries"],
                "battery_seconds": round(time.perf_counter() - t0, 2)}
    finally:
        db.close()


def run_parallel(fn, items, workers):
    t0 = time.perf_counter()
    with ThreadPoolExecutor(max_workers=workers) as pool:
        out = list(pool.map(fn, items))
    return out, time.perf_counter() - t0


# ================================================== spec concurrency scenarios

def test_50_concurrent_withdrawals_exactly_20_succeed(client, wallet_factory):
    w, u = wallet_factory(balance="10000")

    def call(_):
        return post(client, u, withdraw_body(w, "500"))

    res, secs = run_parallel(call, range(50), 50)
    codes = Counter(r.status_code for r in res)
    assert codes[201] == 20 and codes[422] == 30 and set(codes) == {201, 422}, codes
    assert all(r.json()["error"]["type"] == "INSUFFICIENT_BALANCE" for r in res if r.status_code == 422)
    assert balance(client, w) == D("0.0000")
    record("50_concurrent_withdrawals", seconds=round(secs, 2), succeeded=codes[201],
           rejected=codes[422], final_balance="0.0000", **integrity_battery())


def test_20_concurrent_p2p_to_one_receiver_and_ring_without_deadlock(client, wallet_factory):
    senders = [wallet_factory(balance="1000") for _ in range(20)]
    receiver, ru = wallet_factory()

    res, secs = run_parallel(
        lambda s: post(client, s[1], p2p_body(s[0], receiver, "100")), senders, 20)
    assert [r.status_code for r in res] == [201] * 20
    assert balance(client, receiver) == D("2000.0000")
    assert all(balance(client, s[0]) == D("900.0000") for s in senders)

    ring = [wallet_factory(balance="500") for _ in range(20)]       # a->b->c->...->a
    res2, secs2 = run_parallel(
        lambda i: post(client, ring[i][1], p2p_body(ring[i][0], ring[(i + 1) % 20][0], "50")),
        range(20), 20)
    assert [r.status_code for r in res2] == [201] * 20
    assert all(balance(client, r[0]) == D("500.0000") for r in ring)   # net zero each
    record("20_concurrent_p2p", fan_in_seconds=round(secs, 2), ring_seconds=round(secs2, 2),
           deadlocks=0, **integrity_battery())


def test_concurrent_refund_and_reversal_race_many_originals(client, wallet_factory):
    """For 8 payments, race 1 reversal against 3 partial refunds each: the
    money returned never exceeds what was paid."""
    from app.services.transaction_executor import process_transaction
    from app.errors import ApiError

    cases = []
    for _ in range(8):
        w, u = wallet_factory(balance="5000")
        cases.append((w, u, tx(client, u, "MERCHANT_PAYMENT_QR", qr(w, amount="1000")).json()["journal_id"]))

    def attempt(job):
        (w, u, original), kind = job
        try:
            if kind == "reverse":
                body = {"transaction_type": "REVERSAL",
                        "payload": {"original_journal_id": original, "reason": "race"}}
            else:
                body = {"transaction_type": "REFUND_PARTIAL",
                        "payload": {"original_journal_id": original, "currency": "INR",
                                    "reason": "race", "amount": "400", "fee_policy": "PROPORTIONAL"}}
            process_transaction(ADMIN, new_key(), body)
            return "ok"
        except ApiError as exc:
            assert exc.status < 500, exc.error_type
            return "rejected"

    jobs = [(c, k) for c in cases for k in ("reverse", "refund", "refund", "refund")]
    random.Random(7).shuffle(jobs)
    res, secs = run_parallel(attempt, jobs, 16)
    for w, u, original in cases:
        final = balance(client, w)
        assert D("3980.0000") <= final <= D("5000.0000"), final     # paid 1020, never over-returned
    record("refund_reversal_race", seconds=round(secs, 2), jobs=len(jobs),
           succeeded=res.count("ok"), rejected=res.count("rejected"), **integrity_battery())


def test_concurrent_snapshot_creation_during_posting(client, wallet_factory):
    wallets = [wallet_factory(balance="3000") for _ in range(6)]

    def work(i):
        if i % 10 == 0:
            r = client.post("/api/v1/reports/snapshots", headers=A)
            assert r.status_code in (200, 201), r.text
            return ("snap", r.json()["snapshot_id"])
        w, u = wallets[i % 6]
        o, _ = wallets[(i + 1) % 6]
        r = post(client, u, p2p_body(w, o, "1.00"))
        assert r.status_code in (201, 422), r.text
        return ("tx", r.status_code)

    res, secs = run_parallel(work, range(120), 12)
    snaps = {v for k, v in res if k == "snap"}
    for sid in snaps:
        v = client.get(f"/api/v1/reports/snapshots/{sid}/verify", headers=A)
        assert v.status_code == 200 and v.json()["status"] == "CONSISTENT", v.text
    record("snapshots_during_posting", seconds=round(secs, 2), distinct_snapshots=len(snaps),
           all_consistent=True, **integrity_battery())


# ======================================================== randomised loads

def build_world(client, wallet_factory):
    assert put_rate(client, "USD", "INR", "83.42").status_code == 201
    inr = [wallet_factory(balance="20000") for _ in range(14)]
    usd = []
    for _ in range(3):
        u_w, owner = wallet_factory(currency="USD", balance="2000")
        usd.append((u_w, owner, wallet_factory(owner=owner)[0]))
    return inr, usd, make_campaign("CASHBACK"), make_campaign("CASHBACK")


def random_load(client, wallet_factory, n, seed, workers):
    rng = random.Random(seed)
    inr, usd, camp_a, camp_b = build_world(client, wallet_factory)
    created = []                     # (owner, journal_id, kind) for the second phase

    def amount(lo, hi):
        return f"{rng.randint(lo, hi)}.{rng.randint(0, 99):02d}"

    phase_a, phase_b = int(n * 0.85), n - int(n * 0.85)
    ops = []
    for i in range(phase_a):
        kind = rng.choices(
            ["deposit", "card", "withdraw", "p2p", "qr", "fx", "cashback", "points"],
            weights=[12, 8, 14, 30, 16, 6, 8, 6])[0]
        w, u = rng.choice(inr)
        o, _ = rng.choice([x for x in inr if x[0] != w])
        a = amount(1, 700)
        if kind == "deposit":
            ops.append((u, deposit_body(w, a), kind))
        elif kind == "card":
            ops.append((u, card_body(w, a, fee="1"), kind))
        elif kind == "withdraw":
            ops.append((u, withdraw_body(w, a), kind))
        elif kind == "p2p":
            ops.append((u, p2p_body(w, o, a), kind))
        elif kind == "qr":
            ops.append((u, {"transaction_type": "MERCHANT_PAYMENT_QR",
                            "payload": qr(w, amount=a)}, kind))
        elif kind == "fx":
            uw, uo, iw = rng.choice(usd)
            ops.append((uo, {"transaction_type": "FX_CONVERSION", "payload": {
                "source_account_id": uw, "target_account_id": iw, "amount": str(rng.randint(1, 40)),
                "purpose_code": "TRAVEL"}}, kind))
        elif kind == "cashback":
            ops.append((ADMIN, {"transaction_type": "CASHBACK_CREDIT", "payload": {
                "account_id": w, "campaign_code": rng.choice([camp_a, camp_b]),
                "amount": str(rng.randint(1, 20)), "currency": "INR"}}, kind))
        else:
            ops.append((ADMIN, {"transaction_type": "REWARD_POINTS_GRANT", "payload": {
                "account_id": w, "points": rng.randint(10, 500), "reason": "stress"}}, kind))

    outcomes = Counter()
    latencies = []

    def send(op):
        user, body, kind = op
        key = new_key()
        t = time.perf_counter()
        r = post(client, user, body, key)
        latencies.append(time.perf_counter() - t)
        assert r.status_code < 500, (kind, r.status_code, r.text[:300])
        outcomes[(kind, r.status_code)] += 1
        if r.status_code == 201 and kind in ("qr", "deposit"):
            created.append((user, r.json()["journal_id"], kind, key, body))
        return r.status_code

    t0 = time.perf_counter()
    with ThreadPoolExecutor(max_workers=workers) as pool:
        list(pool.map(send, ops))

    # phase B: refunds / reversals / replays of what phase A created
    ops_b = []
    for i in range(phase_b):
        c = created[rng.randrange(len(created))] if created else None
        if not c:
            break
        user, jid, kind, key, body = c
        r = rng.random()
        if kind == "qr" and r < 0.5:
            ops_b.append((ADMIN, {"transaction_type": "REFUND_PARTIAL", "payload": {
                "original_journal_id": jid, "currency": "INR", "reason": "stress",
                "amount": str(rng.randint(1, 40)), "fee_policy": "PROPORTIONAL"}}, "refund", None))
        elif r < 0.75:
            ops_b.append((ADMIN, {"transaction_type": "REVERSAL", "payload": {
                "original_journal_id": jid, "reason": "stress"}}, "reversal", None))
        else:
            ops_b.append((user, body, "replay", key))       # exact idempotent replay

    def send_b(op):
        user, body, kind, key = op
        t = time.perf_counter()
        r = post(client, user, body, key or new_key())
        latencies.append(time.perf_counter() - t)
        assert r.status_code < 500, (kind, r.status_code, r.text[:300])
        if kind == "replay":
            assert r.status_code == 200 and r.headers.get("Idempotent-Replayed") == "true"
        outcomes[(kind, r.status_code)] += 1
        return r.status_code

    with ThreadPoolExecutor(max_workers=workers) as pool:
        list(pool.map(send_b, ops_b))
    secs = time.perf_counter() - t0

    total = sum(outcomes.values())
    assert total == len(ops) + len(ops_b)
    posted = sum(v for (k, c), v in outcomes.items() if c in (200, 201))
    lat = sorted(latencies)
    pct = lambda p: round(lat[min(len(lat) - 1, int(len(lat) * p))] * 1000, 1)
    return secs, total, posted, outcomes, {"p50_ms": pct(.50), "p95_ms": pct(.95), "p99_ms": pct(.99)}


@pytest.mark.parametrize("n,seed,workers", [(500, 11, 8), (1000, 2024, 8)])
def test_randomised_transactions_then_full_integrity(client, wallet_factory, n, seed, workers):
    secs, total, posted, outcomes, lat = random_load(client, wallet_factory, n, seed, workers)
    assert total == n or total >= int(n * 0.9)             # phase B may stop early if nothing to refund
    assert posted >= n * 0.5, (posted, total)
    by_status = Counter()
    for (kind, code), v in outcomes.items():
        by_status[code] += v
    assert not any(c >= 500 for c in by_status)
    record(f"{n}_random_transactions", seconds=round(secs, 2), requests=total, posted=posted,
           throughput_rps=round(total / secs, 1), workers=workers, statuses=dict(by_status),
           kinds=sorted({k for k, _ in outcomes}), **lat, **integrity_battery())
