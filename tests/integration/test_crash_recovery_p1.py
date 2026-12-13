"""P1 Step 2 Stage 7: process-crash recovery and stale PROCESSING idempotency behaviour.

REAL operating-system process termination: each scenario starts `crash_worker.py` as a separate process that runs the
real `process_transaction`, pauses at a lifecycle point, lets the test inspect the database from fresh connections, and is
then killed with `Popen.kill()` (TerminateProcess on Windows, SIGKILL on Linux): no `finally`, rollback hook or atexit
handler runs in the victim. Only the database server cleans up (it rolls back the dead connection's open transactions).
The one exception test (`exception_before_commit`) is a SIMULATED exception, not a kill, and is labelled as such.

What is NOT covered: the HTTP layer. The worker calls `transaction_executor.process_transaction`, the function the
POST /api/v1/transactions route calls; killing a uvicorn process is not exercised, so "the client never receives the
response" is modelled as "the worker prints no RESULT line".

Isolation: everything runs against the disposable database `novapay_crash_p1` (never dropped, never the main `novapay`
database or the regular test database). Unique users and keys per test; no row is deleted. Rows that PostgreSQL itself
never lets the application commit (a committed PROCESSING key) are SYNTHESISED here for the recovery tests and are marked
by the user id prefix `SYN`.
"""

import json
import os
import subprocess
import sys
import time
import uuid
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import text

from tests import crash_support as cs

POINTS = ("after_processing", "before_commit", "after_journal_commit", "after_idem_commit")
EVIDENCE: dict = {}                                    # written to NOVAPAY_CRASH_EVIDENCE_FILE when that is set


@pytest.fixture(scope="module")
def url():
    u = cs.ensure_crash_db()
    yield u
    out = os.environ.get("NOVAPAY_CRASH_EVIDENCE_FILE")
    if out:
        Path(out).write_text(json.dumps(EVIDENCE, indent=2, default=str), encoding="utf-8")


@pytest.fixture(scope="module")
def wd(tmp_path_factory):
    return tmp_path_factory.mktemp("crash")


def uid(prefix="U"):
    return f"{prefix}{uuid.uuid4().hex[:10]}"


def funded(url, wd, user, amount="1000.00"):
    wallet = cs.make_wallet(url, user)
    kind, res = cs.run_once(url, user, f"fund-{uuid.uuid4().hex[:10]}", cs.deposit_body(wallet, amount), workdir=wd)
    assert kind == "RESULT" and res["status"] == 201, (kind, res)
    return wallet


def chain_ok(ev):
    h = ev["hash_chain"]
    return h["status"] == "VERIFIED" and h["failed_checks"] == 0 and h["verified_entries"] == h["ledger_total_entries"]


def balanced(ev):
    return all(d == c for d, c in ev["debits_credits"].values())


def record(name, **stages):
    EVIDENCE[name] = stages


def p2p_setup(url, wd, amount="100.00", funding="1000.00"):
    user = uid()
    a = funded(url, wd, user, funding)
    b = cs.make_wallet(url, f"{user}-recipient")
    return user, f"k-{uuid.uuid4().hex[:12]}", a, b, cs.p2p_body(a, b, amount)


def kill_and_check_dead(w):
    code = w.kill()
    assert code != 0 and not w.alive()
    assert not any(l.startswith(("RESULT", "APIERROR", "CRASH")) for l in w.log), w.log      # client got no response


# ============================================================ 1-4. kill at each lifecycle point (P2P transfer)
def test_kill_after_processing_leaves_nothing_behind_and_the_retry_posts_once(url, wd):
    user, key, a, b, body = p2p_setup(url, wd)
    before = cs.evidence(url, user, key, (a, b))
    w = cs.Worker(url, user, key, body, point="after_processing", workdir=wd)
    w.wait_for("REACHED after_processing")
    paused = cs.evidence(url, user, key, (a, b))
    kill_and_check_dead(w)
    killed = cs.evidence(url, user, key, (a, b))

    # The PROCESSING INSERT lives in the worker's OPEN transaction: no other connection can ever see it.
    for ev in (paused, killed):
        assert ev["idempotency_rows"] == [] and ev["journals"] == [] and ev["ledger_entries_for_request"] == 0
        assert ev["balances"] == before["balances"] and ev["chain_head"] == before["chain_head"]
        assert ev["ledger_entries_total"] == before["ledger_entries_total"] and chain_ok(ev)
    assert cs.q(url, "SELECT count(*) FROM idempotency_keys WHERE user_id = :u AND status = 'PROCESSING'", u=user)[0][0] == 0

    kind, res = cs.run_once(url, user, key, body, workdir=wd)
    assert (kind, res["status"], res["replayed"]) == ("RESULT", 201, False)
    after = cs.evidence(url, user, key, (a, b))
    assert [r["status"] for r in after["idempotency_rows"]] == ["COMPLETED"] and after["idempotency_rows"][0]["generation"] == 1
    assert len(after["journals"]) == 1 and after["ledger_entries_for_request"] == 2 and balanced(after) and chain_ok(after)
    assert after["balances"] == {a: "900.0000", b: "100.0000"}
    replay_kind, replay = cs.run_once(url, user, key, body, workdir=wd)
    assert (replay_kind, replay["status"], replay["replayed"], replay["journal_id"]) == ("RESULT", 200, True, res["journal_id"])
    assert cs.evidence(url, user, key, (a, b))["ledger_entries_total"] == after["ledger_entries_total"]
    record("kill_after_processing", before=before, paused=paused, killed=killed, retry=res, after_retry=after, replay=replay)


def test_kill_before_commit_rolls_everything_back_and_the_chain_stays_contiguous(url, wd):
    user, key, a, b, body = p2p_setup(url, wd)
    before = cs.evidence(url, user, key, (a, b))
    w = cs.Worker(url, user, key, body, point="before_commit", workdir=wd)
    w.wait_for("REACHED before_commit")
    paused = cs.evidence(url, user, key, (a, b))
    kill_and_check_dead(w)
    killed = cs.evidence(url, user, key, (a, b))

    # The journal and entries were written, hashed and chained INSIDE the open transaction: invisible, then rolled back.
    for ev in (paused, killed):
        assert ev["journals"] == [] and ev["idempotency_rows"] == [] and ev["ledger_entries_for_request"] == 0
        assert ev["chain_head"] == before["chain_head"] and ev["balances"] == before["balances"] and chain_ok(ev)

    kind, res = cs.run_once(url, user, key, body, workdir=wd)
    assert (kind, res["status"], res["replayed"]) == ("RESULT", 201, False)
    after = cs.evidence(url, user, key, (a, b))
    head_before, head_after = before["chain_head"][0], after["chain_head"][0]
    assert head_after == head_before + 2                         # exactly the 2 new entries: no gap left by the killed attempt
    assert len(after["journals"]) == 1 and after["balances"] == {a: "900.0000", b: "100.0000"} and chain_ok(after) and balanced(after)
    assert cs.scalar(url, "SELECT count(*) FROM (SELECT chain_position, lag(chain_position) OVER (ORDER BY chain_position) p "
                          "FROM ledger_entries) t WHERE p IS NOT NULL AND chain_position <> p + 1") == 0
    record("kill_before_commit", before=before, paused=paused, killed=killed, retry=res, after_retry=after)


def test_kill_after_the_journal_commit_keeps_the_journal_and_the_retry_adopts_it(url, wd):
    user, key, a, b, body = p2p_setup(url, wd)
    before = cs.evidence(url, user, key, (a, b))
    w = cs.Worker(url, user, key, body, point="after_journal_commit", workdir=wd)
    w.wait_for("REACHED after_journal_commit")
    paused = cs.evidence(url, user, key, (a, b))
    kill_and_check_dead(w)
    killed = cs.evidence(url, user, key, (a, b))

    # The journal COMMITTED on its own session; the bookkeeping row was still uncommitted and died with the process.
    for ev in (paused, killed):
        assert ev["idempotency_rows"] == [] and len(ev["journals"]) == 1 and ev["journals"][0]["status"] == "POSTED"
        assert ev["ledger_entries_for_request"] == 2 and balanced(ev) and chain_ok(ev)
        assert ev["balances"] == {a: "900.0000", b: "100.0000"}
    original = killed["journals"][0]["journal_id"]

    kind, res = cs.run_once(url, user, key, body, workdir=wd)                      # same key, same request
    # The EXISTING journal is returned as a REPLAY (200 + Idempotent-Replayed), never as a new posting (201).
    assert (kind, res["status"], res["replayed"], res["journal_id"]) == ("RESULT", 200, True, original)
    after = cs.evidence(url, user, key, (a, b))
    assert after["ledger_entries_total"] == killed["ledger_entries_total"]         # nothing was posted a second time
    assert len(after["journals"]) == 1 and after["balances"] == killed["balances"] and chain_ok(after)
    assert [(r["status"], r["generation"], r["journal_id"]) for r in after["idempotency_rows"]] == [("COMPLETED", 1, original)]
    again_kind, again = cs.run_once(url, user, key, body, workdir=wd)
    assert (again["status"], again["replayed"], again["journal_id"]) == (200, True, original)
    record("kill_after_journal_commit", before=before, paused=paused, killed=killed, retry=res, after_retry=after, replay=again)


def test_kill_after_the_idempotency_commit_replays_the_stored_response(url, wd):
    user, key, a, b, body = p2p_setup(url, wd)
    before = cs.evidence(url, user, key, (a, b))
    w = cs.Worker(url, user, key, body, point="after_idem_commit", workdir=wd)
    w.wait_for("REACHED after_idem_commit")
    paused = cs.evidence(url, user, key, (a, b))
    kill_and_check_dead(w)
    killed = cs.evidence(url, user, key, (a, b))
    for ev in (paused, killed):
        assert [r["status"] for r in ev["idempotency_rows"]] == ["COMPLETED"] and ev["idempotency_rows"][0]["response_status"] == 201
        assert len(ev["journals"]) == 1 and ev["ledger_entries_for_request"] == 2 and chain_ok(ev)
    original = killed["journals"][0]["journal_id"]
    kind, res = cs.run_once(url, user, key, body, workdir=wd)
    assert (kind, res["status"], res["replayed"], res["journal_id"]) == ("RESULT", 200, True, original)
    after = cs.evidence(url, user, key, (a, b))
    assert after["ledger_entries_total"] == killed["ledger_entries_total"] and after["balances"] == killed["balances"]
    record("kill_after_idem_commit", before=before, paused=paused, killed=killed, retry=res, after_retry=after)


# ============================================================ 5. the defect found by the crash test: one-shot guards
def _bill_setup(url, wd):
    user = uid()
    a = funded(url, wd, user, "1000.00")
    biller = cs.make_biller(url)
    ref = f"REF-{uuid.uuid4().hex[:8]}"
    return user, f"k-{uuid.uuid4().hex[:12]}", a, biller, ref, cs.bill_body(a, biller, ref, "250.00")


def test_bill_payment_killed_after_commit_is_recognised_on_retry_not_rejected(url, wd):
    """Before the fix the retry returned 422 BILL_ALREADY_PAID and stored the key as FAILED/REJECTED although the payment
    HAD posted: the retry re-ran the one-shot guard against the request's own journal."""
    user, key, a, biller, ref, body = _bill_setup(url, wd)
    before = cs.evidence(url, user, key, (a,))
    w = cs.Worker(url, user, key, body, point="after_journal_commit", workdir=wd)
    w.wait_for("REACHED after_journal_commit")
    kill_and_check_dead(w)
    killed = cs.evidence(url, user, key, (a,))
    assert killed["idempotency_rows"] == [] and len(killed["journals"]) == 1 and killed["balances"] == {a: "750.0000"}
    original = killed["journals"][0]["journal_id"]

    kind, res = cs.run_once(url, user, key, body, workdir=wd)
    assert (kind, res.get("status"), res.get("replayed"), res.get("journal_id")) == ("RESULT", 200, True, original), (kind, res)
    after = cs.evidence(url, user, key, (a,))
    assert [(r["status"], r["failure_class"]) for r in after["idempotency_rows"]] == [("COMPLETED", None)]
    assert after["ledger_entries_total"] == killed["ledger_entries_total"] and after["balances"] == {a: "750.0000"} and chain_ok(after)
    record("bill_kill_after_journal_commit", before=before, killed=killed, retry=res, after_retry=after)


def test_the_one_shot_guard_still_rejects_a_different_key_for_the_same_bill(url, wd):
    user, key, a, biller, ref, body = _bill_setup(url, wd)
    kind, res = cs.run_once(url, user, key, body, workdir=wd)
    assert kind == "RESULT" and res["status"] == 201
    kind2, err = cs.run_once(url, user, f"other-{uuid.uuid4().hex[:10]}", body, workdir=wd)       # NEW key, same bill
    assert (kind2, err["status"], err["error_type"]) == ("APIERROR", 422, "BILL_ALREADY_PAID")
    assert cs.balances_of(url, a) == Decimal("750.0000")                                           # paid exactly once
    assert cs.scalar(url, "SELECT count(DISTINCT journal_id) FROM ledger_entries WHERE metadata->>'bill_reference' = :r", r=ref) == 1


def test_a_changed_request_under_the_same_key_after_a_crash_is_a_conflict_not_a_posting(url, wd):
    user, key, a, biller, ref, body = _bill_setup(url, wd)
    w = cs.Worker(url, user, key, body, point="after_journal_commit", workdir=wd)
    w.wait_for("REACHED after_journal_commit")
    kill_and_check_dead(w)
    killed = cs.evidence(url, user, key, (a,))
    changed = cs.bill_body(a, biller, ref, "999.00")
    kind, err = cs.run_once(url, user, key, changed, workdir=wd)
    assert (kind, err["status"], err["error_type"]) == ("APIERROR", 409, "IDEMPOTENCY_CONFLICT"), (kind, err)
    after = cs.evidence(url, user, key, (a,))
    assert after["ledger_entries_total"] == killed["ledger_entries_total"] and after["balances"] == killed["balances"]
    assert len(after["journals"]) == 1 and chain_ok(after)


def test_a_whole_balance_transfer_killed_after_commit_is_recognised_on_retry(url, wd):
    user, key, a, b, body = p2p_setup(url, wd, amount="1000.00", funding="1000.00")
    w = cs.Worker(url, user, key, body, point="after_journal_commit", workdir=wd)
    w.wait_for("REACHED after_journal_commit")
    kill_and_check_dead(w)
    killed = cs.evidence(url, user, key, (a, b))
    assert killed["balances"] == {a: "0.0000", b: "1000.0000"}
    kind, res = cs.run_once(url, user, key, body, workdir=wd)
    assert (kind, res.get("status"), res.get("replayed"), res.get("journal_id")) == \
        ("RESULT", 200, True, killed["journals"][0]["journal_id"]), (kind, res)
    after = cs.evidence(url, user, key, (a, b))
    assert after["ledger_entries_total"] == killed["ledger_entries_total"] and chain_ok(after)


# ============================================================ 6. concurrency and live PROCESSING
def test_concurrent_retries_after_a_post_commit_crash_produce_exactly_one_journal(url, wd):
    user, key, a, b, body = p2p_setup(url, wd)
    w = cs.Worker(url, user, key, body, point="after_journal_commit", workdir=wd)
    w.wait_for("REACHED after_journal_commit")
    kill_and_check_dead(w)
    killed = cs.evidence(url, user, key, (a, b))
    go = Path(wd) / f"go-{uuid.uuid4().hex}"
    workers = [cs.Worker(url, user, key, body, workdir=wd, go_file=str(go)) for _ in range(4)]
    for wk in workers:
        wk.wait_for("READY")                               # every process has finished importing: start them together
    go.write_text("go")
    results = [wk.result() for wk in workers]
    assert all(k == "RESULT" for k, _ in results), results
    ids = {r["journal_id"] for _, r in results}
    assert ids == {killed["journals"][0]["journal_id"]}
    assert all((r["status"], r["replayed"]) == (200, True) for _, r in results)       # recovery is a replay, never a posting
    after = cs.evidence(url, user, key, (a, b))
    assert after["ledger_entries_total"] == killed["ledger_entries_total"] and len(after["journals"]) == 1 and chain_ok(after)
    assert [r["status"] for r in after["idempotency_rows"]] == ["COMPLETED"]
    record("concurrent_recovery_after_post_commit_crash", results=[r for _, r in results], after=after)


def _waiting_on_a_lock(url):
    return cs.scalar(url, "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                          "AND state = 'active' AND wait_event_type = 'Lock'")


def test_a_live_processing_request_is_not_taken_over_by_a_duplicate(url, wd):
    user, key, a, b, body = p2p_setup(url, wd)
    owner = cs.Worker(url, user, key, body, point="after_processing", workdir=wd)
    owner.wait_for("REACHED after_processing")
    duplicate = cs.Worker(url, user, key, body, workdir=wd)
    deadline, blocked = time.time() + 40, False
    while time.time() < deadline and not blocked:                  # wait until the duplicate is waiting for the owner's lock
        blocked = _waiting_on_a_lock(url) >= 1
        time.sleep(0.25)
    assert blocked, "the duplicate should block on the live owner's uncommitted key, not take it over"
    time.sleep(2)
    assert duplicate.alive() and not any(l.startswith(("RESULT", "APIERROR", "CRASH")) for l in duplicate.log)
    live = cs.evidence(url, user, key, (a, b))
    assert live["journals"] == [] and live["ledger_entries_for_request"] == 0           # nobody posted while the owner lives

    owner.release()                                                # the live owner finishes normally
    kind_o, res_o = owner.result()
    kind_d, res_d = duplicate.result()
    assert (kind_o, res_o["status"], res_o["replayed"]) == ("RESULT", 201, False)
    assert (kind_d, res_d["status"], res_d["replayed"], res_d["journal_id"]) == ("RESULT", 200, True, res_o["journal_id"])
    after = cs.evidence(url, user, key, (a, b))
    assert len(after["journals"]) == 1 and after["ledger_entries_for_request"] == 2 and chain_ok(after)
    record("live_processing_not_taken_over", live=live, owner=res_o, duplicate=res_d, after=after)


def test_a_waiting_duplicate_becomes_the_owner_only_when_the_owner_is_killed(url, wd):
    user, key, a, b, body = p2p_setup(url, wd)
    owner = cs.Worker(url, user, key, body, point="after_processing", workdir=wd)
    owner.wait_for("REACHED after_processing")
    duplicate = cs.Worker(url, user, key, body, workdir=wd)
    deadline = time.time() + 40
    while time.time() < deadline and _waiting_on_a_lock(url) < 1:
        time.sleep(0.25)
    assert _waiting_on_a_lock(url) >= 1 and duplicate.alive()
    kill_and_check_dead(owner)                                     # the owner dies: its uncommitted key vanishes
    kind, res = duplicate.result()
    assert (kind, res["status"], res["replayed"]) == ("RESULT", 201, False)         # recovery by the duplicate, as new owner
    after = cs.evidence(url, user, key, (a, b))
    assert len(after["journals"]) == 1 and after["ledger_entries_for_request"] == 2 and chain_ok(after) and balanced(after)
    assert after["balances"] == {a: "900.0000", b: "100.0000"}
    record("duplicate_recovers_after_owner_killed", result=res, after=after)


# ============================================================ 7. stale PROCESSING keys (synthesised: the code never commits one)
def _synthesise_stale_processing(url, user, key, body, age_minutes=120):
    from src.services import transaction_executor as te
    cs.q  # noqa: B018 - clarity: uses the disposable DB only
    db = cs.session(url)
    try:
        db.execute(text("""INSERT INTO idempotency_keys (user_id, idempotency_key, generation, endpoint, request_hash, status,
                                                         expires_at, created_at, updated_at)
                           VALUES (:u, :k, 1, :e, :h, 'PROCESSING', now() + interval '23 hours',
                                   now() - make_interval(mins => :age), now() - make_interval(mins => :age))"""),
                   {"u": user, "k": key, "e": te.ENDPOINT, "h": te.canonical_hash(body), "age": age_minutes})
        db.commit()
    finally:
        db.close()


def test_a_stale_processing_key_can_be_identified_and_a_fresh_one_is_not(url, wd):
    from src.services import transaction_executor as te
    user = uid("SYN")
    a = funded(url, wd, user)
    b = cs.make_wallet(url, f"{user}-r")
    old_key, new_key = f"stale-{uuid.uuid4().hex[:8]}", f"fresh-{uuid.uuid4().hex[:8]}"
    _synthesise_stale_processing(url, user, old_key, cs.p2p_body(a, b, "10.00"), age_minutes=180)
    _synthesise_stale_processing(url, user, new_key, cs.p2p_body(a, b, "11.00"), age_minutes=1)
    db = cs.session(url)
    try:
        stale = te.stale_processing_keys(db, older_than_seconds=900)
    finally:
        db.close()
    mine = [r for r in stale if r["user_id"] == user]
    assert [r["idempotency_key"] for r in mine] == [old_key]
    assert mine[0]["status"] == "PROCESSING" and mine[0]["age_seconds"] >= 180 * 60 - 60 and mine[0]["journal_id"] is None


def test_a_stale_processing_key_is_recovered_by_a_retry_and_posts_once(url, wd):
    user = uid("SYN")
    a = funded(url, wd, user)
    b = cs.make_wallet(url, f"{user}-r")
    key, body = f"stale-{uuid.uuid4().hex[:8]}", cs.p2p_body(a, b, "40.00")
    _synthesise_stale_processing(url, user, key, body)
    before = cs.evidence(url, user, key, (a, b))
    assert [r["status"] for r in before["idempotency_rows"]] == ["PROCESSING"] and before["journals"] == []
    kind, res = cs.run_once(url, user, key, body, workdir=wd)
    assert (kind, res["status"], res["replayed"]) == ("RESULT", 201, False)
    after = cs.evidence(url, user, key, (a, b))
    assert [(r["status"], r["generation"]) for r in after["idempotency_rows"]] == [("COMPLETED", 1)]       # same generation, same ledger key
    assert after["journals"][0]["key"].endswith(":g1") and len(after["journals"]) == 1
    assert after["balances"] == {a: "960.0000", b: "40.0000"} and chain_ok(after) and balanced(after)
    kind2, res2 = cs.run_once(url, user, key, body, workdir=wd)
    assert (res2["status"], res2["replayed"]) == (200, True)
    record("stale_processing_recovered", before=before, retry=res, after=after)


def test_a_stale_processing_key_with_a_different_request_is_a_conflict(url, wd):
    user = uid("SYN")
    a = funded(url, wd, user)
    b = cs.make_wallet(url, f"{user}-r")
    key = f"stale-{uuid.uuid4().hex[:8]}"
    _synthesise_stale_processing(url, user, key, cs.p2p_body(a, b, "40.00"))
    kind, err = cs.run_once(url, user, key, cs.p2p_body(a, b, "41.00"), workdir=wd)
    assert (kind, err["status"], err["error_type"]) == ("APIERROR", 409, "IDEMPOTENCY_CONFLICT")
    assert cs.evidence(url, user, key, (a, b))["journals"] == []


def test_concurrent_recovery_workers_cannot_both_process_a_stale_key(url, wd):
    user = uid("SYN")
    a = funded(url, wd, user)
    b = cs.make_wallet(url, f"{user}-r")
    key, body = f"stale-{uuid.uuid4().hex[:8]}", cs.p2p_body(a, b, "25.00")
    _synthesise_stale_processing(url, user, key, body)
    go = Path(wd) / f"go-{uuid.uuid4().hex}"
    workers = [cs.Worker(url, user, key, body, workdir=wd, go_file=str(go)) for _ in range(4)]
    for wk in workers:
        wk.wait_for("READY")
    go.write_text("go")
    results = [wk.result() for wk in workers]
    assert all(k == "RESULT" for k, _ in results), results
    assert sorted((r["status"], r["replayed"]) for _, r in results) == [(200, True)] * 3 + [(201, False)]
    assert len({r["journal_id"] for _, r in results}) == 1
    after = cs.evidence(url, user, key, (a, b))
    assert len(after["journals"]) == 1 and after["ledger_entries_for_request"] == 2 and chain_ok(after) and balanced(after)
    assert after["balances"] == {a: "975.0000", b: "25.0000"}
    record("concurrent_stale_recovery", results=[r for _, r in results], after=after)


def test_no_scenario_ever_commits_a_processing_key(url):
    """Across every kill scenario above, the only committed PROCESSING rows are the ones this module synthesised."""
    rows = cs.q(url, "SELECT user_id, idempotency_key FROM idempotency_keys WHERE status = 'PROCESSING' "
                     "AND user_id NOT LIKE 'SYN%'")
    assert rows == []


# ============================================================ 8. completed requests, the idempotency window
def test_a_completed_request_is_never_posted_again_by_replays_or_races(url, wd):
    user, key, a, b, body = p2p_setup(url, wd)
    kind, first = cs.run_once(url, user, key, body, workdir=wd)
    assert first["status"] == 201
    base = cs.evidence(url, user, key, (a, b))
    go = Path(wd) / f"go-{uuid.uuid4().hex}"
    workers = [cs.Worker(url, user, key, body, workdir=wd, go_file=str(go)) for _ in range(4)]
    for wk in workers:
        wk.wait_for("READY")
    go.write_text("go")
    results = [wk.result() for wk in workers]
    assert all(r["status"] == 200 and r["replayed"] and r["journal_id"] == first["journal_id"] for _, r in results)
    after = cs.evidence(url, user, key, (a, b))
    assert after["ledger_entries_total"] == base["ledger_entries_total"] and after["balances"] == base["balances"]


def test_after_the_24h_window_the_same_key_is_by_design_a_new_request(url, wd):
    """Documented boundary (spec A9): an expired key starts generation 2 with its own ledger key. This is NOT crash
    related; it is shown so the limit of the idempotency guarantee is evidence-based."""
    user, key, a, b, body = p2p_setup(url, wd)
    kind, first = cs.run_once(url, user, key, body, workdir=wd)
    db = cs.session(url)
    try:
        db.execute(text("UPDATE idempotency_keys SET expires_at = now() - interval '1 minute' "
                        "WHERE user_id = :u AND idempotency_key = :k"), {"u": user, "k": key})
        db.commit()
    finally:
        db.close()
    kind2, second = cs.run_once(url, user, key, body, workdir=wd)
    assert second["status"] == 201 and second["replayed"] is False and second["journal_id"] != first["journal_id"]
    after = cs.evidence(url, user, key, (a, b))
    assert sorted(j["key"].rsplit(":", 1)[1] for j in after["journals"]) == ["g1", "g2"]
    assert after["idempotency_rows"][0]["generation"] == 2 and chain_ok(after)


# ============================================================ 9. failures and retry classification across processes
def test_a_rejected_request_is_persisted_across_processes_and_can_be_retried(url, wd):
    user = uid()
    a = cs.make_wallet(url, user)                               # unfunded
    b = cs.make_wallet(url, f"{user}-r")
    key, body = f"k-{uuid.uuid4().hex[:10]}", cs.p2p_body(a, b, "50.00")
    kind, err = cs.run_once(url, user, key, body, workdir=wd)
    assert (kind, err["status"]) == ("APIERROR", 422) and "INSUFFICIENT" in err["error_type"].upper()
    ev = cs.evidence(url, user, key, (a, b))
    assert [(r["status"], r["failure_class"]) for r in ev["idempotency_rows"]] == [("FAILED", "REJECTED")]
    assert ev["journals"] == [] and ev["ledger_entries_for_request"] == 0
    funding_key = f"fund-{uuid.uuid4().hex[:8]}"
    assert cs.run_once(url, user, funding_key, cs.deposit_body(a, "100.00"), workdir=wd)[1]["status"] == 201
    kind2, res = cs.run_once(url, user, key, body, workdir=wd)                  # FAILED keys may be retried (same key)
    assert (kind2, res["status"], res["replayed"]) == ("RESULT", 201, False)
    after = cs.evidence(url, user, key, (a, b))
    assert [(r["status"], r["failure_class"], r["generation"]) for r in after["idempotency_rows"]] == [("COMPLETED", None, 1)]
    assert after["balances"] == {a: "50.0000", b: "50.0000"} and chain_ok(after)


def test_simulated_exception_before_commit_leaves_no_trace(url, wd):
    """SIMULATED failure (an exception, not a process kill): the application's own rollback path runs."""
    user, key, a, b, body = p2p_setup(url, wd)
    before = cs.evidence(url, user, key, (a, b))
    w = cs.Worker(url, user, key, body, point="exception_before_commit", workdir=wd)
    kind, res = w.result()
    assert kind == "CRASH" and res["type"] == "RuntimeError"
    after = cs.evidence(url, user, key, (a, b))
    assert after["idempotency_rows"] == [] and after["journals"] == [] and after["balances"] == before["balances"]
    assert after["chain_head"] == before["chain_head"] and chain_ok(after)
    kind2, res2 = cs.run_once(url, user, key, body, workdir=wd)
    assert (kind2, res2["status"]) == ("RESULT", 201)


# ============================================================ 10. the harness itself is safe
def test_the_worker_refuses_to_run_against_any_non_disposable_database(wd):
    for name in ("novapay", "novapay_test"):
        from sqlalchemy.engine import make_url
        bad = make_url(os.environ["DATABASE_URL"]).set(database=name).render_as_string(hide_password=False)
        body = Path(wd) / "refuse.json"
        body.write_text("{}")
        out = subprocess.run([sys.executable, str(cs.WORKER), "--user", "u", "--key", "k", "--body-file", str(body)],
                             env={**os.environ, "DATABASE_URL": bad, "PYTHONPATH": str(cs.APP_PARENT)},
                             capture_output=True, text=True, timeout=60)
        assert out.returncode == 3 and out.stdout.startswith("REFUSED"), (name, out.stdout, out.stderr)


def test_the_disposable_database_is_separate_from_the_main_and_the_test_database(url):
    from sqlalchemy.engine import make_url
    name = make_url(url).database
    assert name == "novapay_crash_p1" and name not in ("novapay", make_url(os.environ["DATABASE_URL"]).database)
