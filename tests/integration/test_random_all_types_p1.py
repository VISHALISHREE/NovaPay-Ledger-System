"""P1: deterministic randomised run over ALL 20 transaction types with exact per-currency checks.

Differences from the Stage 8 stress test (which stays as it is):
  * covers all 20 specified types (the Stage 8 mix used 11 kinds), exactly N/20 successful postings of
    each type - a uniform, not weighted, distribution;
  * deterministic: the schedule and the amounts come from `random.Random(seed)`; the same seed gives the
    same sequence of requests;
  * sequential (no threads) so the outcome is reproducible; concurrency is covered by other tests;
  * strict: EVERY scheduled posting must succeed (no tolerated 422s);
  * exact assertions, not counts: per-currency debits == credits (differences are exactly 0.0000) on the
    whole ledger, on the entries created by this run alone, per journal, from the snapshot cache and from
    the ledger, plus full hash-chain verification and snapshot reconciliation.

Each scheduled operation also performs its own setup postings (fund a wallet, disburse a loan, take a
payment before a refund, ...). Those are counted separately and are NOT part of the N.
"""

import json
import os
import random
import tempfile
from collections import Counter
from datetime import datetime, timezone

import pytest
from sqlalchemy import text

from src.database import SessionLocal
from src.services.audit_service import verify_chain
from src.services.trial_balance_service import generate_trial_balance, reconcile_snapshots
from tests.p1_support import BUILDERS, make_env, post_body
from tests.integration.test_api_transactions import assert_balanced


def _baseline():
    db = SessionLocal()
    try:
        return db.execute(text("SELECT COALESCE(max(chain_position), 0), count(*) FROM ledger_entries")).one()
    finally:
        db.close()


def _by_currency(db, where="", params=None):
    rows = db.execute(text(f"""
        SELECT TRIM(currency),
               COALESCE(SUM(amount) FILTER (WHERE entry_type='DEBIT'), 0),
               COALESCE(SUM(amount) FILTER (WHERE entry_type='CREDIT'), 0)
        FROM ledger_entries {where} GROUP BY 1 ORDER BY 1"""), params or {}).all()
    return {c: (d, cr) for c, d, cr in rows}


@pytest.mark.parametrize("n,seed", [(500, 20260101), (1000, 20260102)], ids=["500", "1000"])
def test_random_sequence_over_all_20_types_keeps_every_currency_exactly_balanced(
        client, wallet_factory, n, seed):
    assert n % 20 == 0
    per_type = n // 20
    env = make_env(client, wallet_factory)

    schedule = [(num, name, ok) for num, name, ok, _bad, _edge in BUILDERS for _ in range(per_type)]
    random.Random(seed).shuffle(schedule)
    assert len(schedule) == n and Counter(s[1] for s in schedule) == {b[1]: per_type for b in BUILDERS}

    base_pos, base_count = _baseline()
    posted_types, journal_ids = Counter(), []

    for i, (num, name, ok) in enumerate(schedule):
        rng = random.Random(f"{seed}:{i}")
        user, body, check = ok(env, rng)
        assert body["transaction_type"] == name
        r = post_body(env, user, body)
        assert r.status_code == 201, (i, name, r.status_code, r.text[:300])
        out = r.json()
        assert out["transaction_type"] == name and out["status"] == "POSTED"
        assert_balanced(out)
        check(out)
        posted_types[name] += 1
        journal_ids.append(out["journal_id"])

    # --- every type was exercised exactly N/20 times and every scheduled posting succeeded
    assert posted_types == {b[1]: per_type for b in BUILDERS}
    assert len(set(journal_ids)) == n

    db = SessionLocal()
    try:
        # --- exact per-currency trial balance, three independent ways
        whole = _by_currency(db)
        run = _by_currency(db, "WHERE chain_position > :p", {"p": base_pos})
        assert {"INR", "USD"} <= set(run), run                       # the run really was multi-currency
        for cur, (debits, credits) in {**whole}.items():
            assert debits == credits, ("whole ledger", cur, debits, credits)
        for cur, (debits, credits) in run.items():
            assert debits == credits, ("this run", cur, debits, credits)

        unbalanced = db.execute(text("""
            SELECT journal_id FROM ledger_entries WHERE chain_position > :p
            GROUP BY journal_id, currency
            HAVING SUM(CASE WHEN entry_type='DEBIT' THEN amount ELSE -amount END) <> 0"""),
            {"p": base_pos}).all()
        assert unbalanced == []

        for source, report in (("snapshots", generate_trial_balance(db)),
                               ("ledger", generate_trial_balance(db, as_of=datetime.now(timezone.utc)))):
            assert report["balanced"] is True, source
            for cur in report["totals_by_currency"]:
                assert cur["difference"] == "0.0000" and cur["balanced"] is True, (source, cur)

        # --- the run created ledger rows for every type's journals only through the posting path
        new_entries = db.execute(text("SELECT count(*) FROM ledger_entries")).scalar_one() - base_count
        assert new_entries >= 2 * n
        in_run = db.execute(text("SELECT count(DISTINCT journal_id) FROM ledger_entries "
                                 "WHERE journal_id = ANY(CAST(:ids AS uuid[]))"),
                            {"ids": journal_ids}).scalar_one()
        assert in_run == n

        # --- tamper evidence and derived data still agree
        chain = verify_chain(db)
        assert chain["status"] == "VERIFIED", chain.get("errors") or chain
        recon = reconcile_snapshots(db)
        assert recon["status"] == "OK"

        # One machine-readable line so the evidence can be captured with `pytest -rP`.
        summary = {
            "n": n, "seed": seed,
            "posted_by_type": dict(sorted(posted_types.items())),
            "distinct_journals": len(set(journal_ids)),
            "entries_created_by_run_and_setup": new_entries,
            "run_slice_by_currency": {c: {"debits": str(d), "credits": str(cr), "difference": str(d - cr)}
                                      for c, (d, cr) in run.items()},
            "whole_ledger_by_currency": {c: {"debits": str(d), "credits": str(cr), "difference": str(d - cr)}
                                         for c, (d, cr) in whole.items()},
            "trial_balance_snapshots_balanced": True, "trial_balance_ledger_balanced": True,
            "chain_status": chain["status"], "chain_entries_verified": chain["verified_entries"],
            "reconciliation_status": recon["status"],
        }
        line = json.dumps(summary, sort_keys=True)
        print("P1SUMMARY " + line)
        try:                                   # evidence file is a convenience; never fail the test on it
            with open(os.path.join(tempfile.gettempdir(), f"p1_summary_{n}.json"), "w") as fh:
                fh.write(line)
        except OSError:
            pass
    finally:
        db.close()
