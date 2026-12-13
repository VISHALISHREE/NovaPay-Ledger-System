"""P1 Step 2: persisted request hash and hash-first crash recovery (migration 026, ADR-008 Decision 4).

Every scenario uses REAL OS process kills (see test_crash_recovery_p1.py) against the disposable `novapay_crash_p1`
database. The victim is killed after its journal COMMITTED but before its idempotency row did, so the retry finds a journal
under its ledger key and no bookkeeping row. The recovery path must identify that journal by the stored request hash, BEFORE
`handler.build` / `check_limits` / any state-dependent validation (the `--forbid-build` worker flag makes either of them
raise, so a regression cannot pass silently).

A  same request after a crash is adopted without rebuilding        B  a changed amount is a 409 and the original still recovers
C  a changed UNPOSTED field is a 409 (full-body hash)              D  a time-dependent handler (FX) recovers after the rate moved
E  bill payment: bill state changed, same request recovers, a different key is still rejected
F  legacy journals (NULL hash): conservative path, never backfilled   G  concurrent recovery   H  integrity of the column
"""

import uuid
from pathlib import Path

import pytest
from sqlalchemy import text

from src.services.transaction_executor import canonical_hash
from tests import crash_support as cs
from tests.integration.test_crash_recovery_p1 import _bill_setup, balanced, chain_ok, funded, kill_and_check_dead, p2p_setup, uid

NO_BUILD = ("--forbid-build",)


@pytest.fixture(scope="module")
def url():
    return cs.ensure_crash_db()


@pytest.fixture(scope="module")
def wd(tmp_path_factory):
    return tmp_path_factory.mktemp("hashrec")


def crash_after_commit(url, wd, user, key, body, wallets, flags=()):
    w = cs.Worker(url, user, key, body, point="after_journal_commit", workdir=wd, flags=flags)
    w.wait_for("REACHED after_journal_commit")
    kill_and_check_dead(w)
    ev = cs.evidence(url, user, key, wallets)
    assert ev["idempotency_rows"] == [] and len(ev["journals"]) == 1 and ev["journals"][0]["status"] == "POSTED"
    return ev


def stored_hash(url, journal_id):
    h = cs.scalar(url, "SELECT request_hash FROM journal_transactions WHERE journal_id = :j", j=journal_id)
    return h.strip() if h else None


def retry(url, wd, user, key, body, flags=()):
    w = cs.Worker(url, user, key, body, workdir=wd, flags=flags)
    kind, res = w.result()
    return kind, res, w


def journal_snapshot(url, journal_id):
    return (cs.q(url, "SELECT transaction_type, idempotency_key, status, request_hash, description FROM journal_transactions "
                      "WHERE journal_id = :j", j=journal_id)[0],
            cs.q(url, "SELECT entry_id, account_id, entry_type, amount, chain_position, hash, previous_hash FROM ledger_entries "
                      "WHERE journal_id = :j ORDER BY chain_position", j=journal_id))


# ============================================================ A. same request after a crash
def test_A_a_normal_posting_stores_the_canonical_request_hash_with_the_journal(url, wd):
    user, key, a, b, body = p2p_setup(url, wd)
    kind, res = cs.run_once(url, user, key, body, workdir=wd)
    assert (kind, res["status"], res["replayed"]) == ("RESULT", 201, False)
    assert stored_hash(url, res["journal_id"]) == canonical_hash(body)       # endpoint + complete body, hex sha256 (no raw body)
    assert cs.scalar(url, "SELECT length(request_hash) FROM journal_transactions WHERE journal_id = :j", j=res["journal_id"]) == 64


def test_A_the_same_request_after_a_post_commit_crash_is_adopted_without_rebuilding(url, wd):
    user, key, a, b, body = p2p_setup(url, wd)
    killed = crash_after_commit(url, wd, user, key, body, (a, b))
    original = killed["journals"][0]["journal_id"]
    assert stored_hash(url, original) == canonical_hash(body)                 # committed in the SAME transaction as the journal
    before = journal_snapshot(url, original)

    kind, res, w = retry(url, wd, user, key, body, NO_BUILD)
    assert (kind, res["status"], res["replayed"], res["journal_id"]) == ("RESULT", 200, True, original), (kind, res)
    assert not any(l in ("BUILD_CALLED", "CHECK_LIMITS_CALLED") for l in w.log)   # identified BEFORE build / check_limits
    after = cs.evidence(url, user, key, (a, b))
    assert after["ledger_entries_total"] == killed["ledger_entries_total"] and after["chain_head"] == killed["chain_head"]
    assert after["balances"] == killed["balances"] and len(after["journals"]) == 1 and chain_ok(after) and balanced(after)
    assert journal_snapshot(url, original) == before                          # journal, entries, hashes, request_hash untouched
    assert [(r["status"], r["generation"], r["journal_id"], r["response_status"]) for r in after["idempotency_rows"]] == \
        [("COMPLETED", 1, original, 201)]
    kind2, again, _ = retry(url, wd, user, key, body, NO_BUILD)               # now an ordinary stored-response replay
    assert (kind2, again["status"], again["replayed"], again["journal_id"]) == ("RESULT", 200, True, original)


# ============================================================ B. changed amount
def test_B_a_changed_amount_is_a_conflict_and_the_original_can_still_recover_afterwards(url, wd):
    user, key, a, biller, ref, body = _bill_setup(url, wd)
    killed = crash_after_commit(url, wd, user, key, body, (a,))
    original = killed["journals"][0]["journal_id"]
    before = journal_snapshot(url, original)

    changed = cs.bill_body(a, biller, ref, "999.00")
    for _ in range(2):                                                         # repeating the bad request changes nothing
        kind, err, w = retry(url, wd, user, key, changed, NO_BUILD)
        assert (kind, err["status"], err["error_type"]) == ("APIERROR", 409, "IDEMPOTENCY_CONFLICT"), (kind, err)
        assert not any(l in ("BUILD_CALLED", "CHECK_LIMITS_CALLED") for l in w.log)
        mid = cs.evidence(url, user, key, (a,))
        assert mid["idempotency_rows"] == []                                   # the key is NOT poisoned by the wrong request
        assert mid["ledger_entries_total"] == killed["ledger_entries_total"] and mid["balances"] == killed["balances"]
        assert journal_snapshot(url, original) == before and stored_hash(url, original) == canonical_hash(body)

    kind, res, _ = retry(url, wd, user, key, body, NO_BUILD)                   # the ORIGINAL request recovers afterwards
    assert (kind, res["status"], res["replayed"], res["journal_id"]) == ("RESULT", 200, True, original)
    after = cs.evidence(url, user, key, (a,))
    assert [r["status"] for r in after["idempotency_rows"]] == ["COMPLETED"] and chain_ok(after)
    assert after["ledger_entries_total"] == killed["ledger_entries_total"] and after["balances"] == {a: "750.0000"}


# ============================================================ C. changed unposted field
def test_C_a_changed_field_that_never_reaches_the_ledger_is_still_a_conflict(url, wd):
    user, key, a, b, body = p2p_setup(url, wd)
    killed = crash_after_commit(url, wd, user, key, body, (a, b))
    original = killed["journals"][0]["journal_id"]
    changed = {**body, "client_reference": "a-different-unposted-field"}      # not in any entry: entry comparison alone would accept
    assert canonical_hash(changed) != canonical_hash(body)
    kind, err, _ = retry(url, wd, user, key, changed, NO_BUILD)
    assert (kind, err["status"], err["error_type"]) == ("APIERROR", 409, "IDEMPOTENCY_CONFLICT"), (kind, err)
    mid = cs.evidence(url, user, key, (a, b))
    assert mid["idempotency_rows"] == [] and mid["ledger_entries_total"] == killed["ledger_entries_total"]
    kind, res, _ = retry(url, wd, user, key, body, NO_BUILD)
    assert (kind, res["status"], res["replayed"], res["journal_id"]) == ("RESULT", 200, True, original)


# ============================================================ D. time-dependent handler
def test_D_a_time_dependent_handler_recovers_after_the_rate_moved_without_rebuilding(url, wd):
    user = uid()
    inr = funded(url, wd, user, "100000.00")
    usd = cs.make_wallet(url, user, "USD")
    cs.add_rate(url, "USD", "INR", "83.42")
    key, body = f"k-{uuid.uuid4().hex[:12]}", cs.fx_body(inr, usd, "8342.00")
    killed = crash_after_commit(url, wd, user, key, body, (inr, usd))
    original = killed["journals"][0]["journal_id"]
    before = journal_snapshot(url, original)

    cs.add_rate(url, "USD", "INR", "90.00")                                    # the market moved after the commit
    kind, res, w = retry(url, wd, user, key, body, NO_BUILD)
    assert (kind, res["status"], res["replayed"], res["journal_id"]) == ("RESULT", 200, True, original), (kind, res)
    assert not any(l in ("BUILD_CALLED", "CHECK_LIMITS_CALLED") for l in w.log)
    after = cs.evidence(url, user, key, (inr, usd))
    assert after["ledger_entries_total"] == killed["ledger_entries_total"] and after["balances"] == killed["balances"]
    assert journal_snapshot(url, original) == before and chain_ok(after) and balanced(after)

    # Control: a genuinely NEW key is a NEW conversion, priced at the moved rate (nothing is suppressed for new keys).
    kind, fresh, _ = retry(url, wd, user, f"other-{uuid.uuid4().hex[:8]}", body)
    assert kind == "RESULT" and fresh["status"] == 201 and fresh["journal_id"] != original


# ============================================================ E. bill payment
def test_E_bill_state_changed_same_request_recovers_but_a_different_key_is_still_rejected(url, wd):
    user, key, a, biller, ref, body = _bill_setup(url, wd)
    killed = crash_after_commit(url, wd, user, key, body, (a,))
    original = killed["journals"][0]["journal_id"]
    assert cs.scalar(url, "SELECT count(DISTINCT journal_id) FROM ledger_entries WHERE metadata->>'bill_reference' = :r", r=ref) == 1

    kind, res, w = retry(url, wd, user, key, body, NO_BUILD)                   # the bill is "already paid" - by this very request
    assert (kind, res["status"], res["replayed"], res["journal_id"]) == ("RESULT", 200, True, original), (kind, res)
    assert not any(l in ("BUILD_CALLED", "CHECK_LIMITS_CALLED") for l in w.log)

    kind, err, _ = retry(url, wd, user, f"other-{uuid.uuid4().hex[:10]}", body)   # different key, same bill: one-shot guard holds
    assert (kind, err["status"], err["error_type"]) == ("APIERROR", 422, "BILL_ALREADY_PAID")
    after = cs.evidence(url, user, key, (a,))
    assert after["balances"] == {a: "750.0000"} and after["ledger_entries_total"] == killed["ledger_entries_total"]
    assert cs.scalar(url, "SELECT count(DISTINCT journal_id) FROM ledger_entries WHERE metadata->>'bill_reference' = :r", r=ref) == 1


# ============================================================ F. legacy journals (request_hash NULL)
def test_F_a_legacy_journal_has_a_null_hash_and_is_recovered_conservatively_never_backfilled(url, wd):
    user, key, a, biller, ref, body = _bill_setup(url, wd)
    killed = crash_after_commit(url, wd, user, key, body, (a,), flags=("--legacy-null-hash",))
    original = killed["journals"][0]["journal_id"]
    assert stored_hash(url, original) is None                                  # emulates a journal posted before migration 026
    before = journal_snapshot(url, original)

    # Not adopted blindly: the request IS rebuilt (the forbid-build worker therefore fails instead of adopting).
    kind, res, w = retry(url, wd, user, key, body, NO_BUILD)
    assert kind == "CRASH" and "BUILD_CALLED" in w.log, (kind, res)
    assert cs.evidence(url, user, key, (a,))["idempotency_rows"] == []

    # Conservative compatibility path: rebuild, skip only the one-shot guards, verify EVERY entry, return as a replay.
    kind, res, w = retry(url, wd, user, key, body)
    assert (kind, res["status"], res["replayed"], res["journal_id"]) == ("RESULT", 200, True, original), (kind, res)
    after = cs.evidence(url, user, key, (a,))
    assert after["ledger_entries_total"] == killed["ledger_entries_total"] and after["balances"] == {a: "750.0000"}
    assert stored_hash(url, original) is None                                  # never invented, never backfilled
    assert journal_snapshot(url, original) == before and chain_ok(after)


def test_F_a_changed_request_against_a_legacy_journal_is_still_a_conflict(url, wd):
    user, key, a, biller, ref, body = _bill_setup(url, wd)
    killed = crash_after_commit(url, wd, user, key, body, (a,), flags=("--legacy-null-hash",))
    kind, err, _ = retry(url, wd, user, key, cs.bill_body(a, biller, ref, "999.00"))
    assert (kind, err["status"], err["error_type"]) == ("APIERROR", 409, "IDEMPOTENCY_CONFLICT"), (kind, err)
    after = cs.evidence(url, user, key, (a,))
    assert after["ledger_entries_total"] == killed["ledger_entries_total"] and chain_ok(after)
    assert stored_hash(url, killed["journals"][0]["journal_id"]) is None


# ============================================================ G. concurrent recovery
def test_G_concurrent_recovery_posts_nothing_and_every_answer_matches_the_api_contract(url, wd):
    user, key, a, b, body = p2p_setup(url, wd)
    killed = crash_after_commit(url, wd, user, key, body, (a, b))
    original = killed["journals"][0]["journal_id"]
    changed = {**body, "client_reference": "different"}
    go = Path(wd) / f"go-{uuid.uuid4().hex}"
    racers = [cs.Worker(url, user, key, body, workdir=wd, go_file=str(go), flags=NO_BUILD) for _ in range(4)]
    racers += [cs.Worker(url, user, key, changed, workdir=wd, go_file=str(go), flags=NO_BUILD) for _ in range(2)]
    for r in racers:
        r.wait_for("READY")
    go.write_text("go")
    results = [r.result() for r in racers]
    good, bad = results[:4], results[4:]
    assert all(k == "RESULT" and (r["status"], r["replayed"], r["journal_id"]) == (200, True, original) for k, r in good), good
    assert all(k == "APIERROR" and (r["status"], r["error_type"]) == (409, "IDEMPOTENCY_CONFLICT") for k, r in bad), bad
    after = cs.evidence(url, user, key, (a, b))
    assert len(after["journals"]) == 1 and after["ledger_entries_total"] == killed["ledger_entries_total"]
    assert [(r["status"], r["generation"]) for r in after["idempotency_rows"]] == [("COMPLETED", 1)] and chain_ok(after)
    assert after["balances"] == killed["balances"]


# ============================================================ H. integrity of the column and of the ledger
def _must_fail(url, sql, needle, **p):
    db = cs.session(url)
    try:
        with pytest.raises(Exception) as exc:
            db.execute(text(sql), p)
        assert needle in str(exc.value)
    finally:
        db.rollback()
        db.close()


def test_H_the_request_hash_cannot_be_changed_cleared_or_backfilled_by_ordinary_updates(url, wd):
    user, key, a, b, body = p2p_setup(url, wd)
    killed = crash_after_commit(url, wd, user, key, body, (a, b))
    jid = killed["journals"][0]["journal_id"]
    _must_fail(url, "UPDATE journal_transactions SET request_hash = :h WHERE journal_id = :j", "write-once", h="0" * 64, j=jid)
    _must_fail(url, "UPDATE journal_transactions SET request_hash = NULL WHERE journal_id = :j", "write-once", j=jid)
    assert stored_hash(url, jid) == canonical_hash(body)

    luser, lkey, la, lb, lbody = p2p_setup(url, wd)
    legacy = crash_after_commit(url, wd, luser, lkey, lbody, (la, lb), flags=("--legacy-null-hash",))
    ljid = legacy["journals"][0]["journal_id"]
    _must_fail(url, "UPDATE journal_transactions SET request_hash = :h WHERE journal_id = :j", "write-once", h="1" * 64, j=ljid)
    assert stored_hash(url, ljid) is None                                      # no backfill, even by a privileged-looking UPDATE

    # An update that does not touch the column is not blocked by the new trigger (the existing rules still apply to it).
    db = cs.session(url)
    try:
        db.execute(text("UPDATE journal_transactions SET description = description WHERE journal_id = :j"), {"j": jid})
        db.rollback()
    finally:
        db.close()


def test_H_ledger_immutability_is_intact(url, wd):
    user, key, a, b, body = p2p_setup(url, wd)
    killed = crash_after_commit(url, wd, user, key, body, (a, b))
    jid = killed["journals"][0]["journal_id"]
    _must_fail(url, "UPDATE ledger_entries SET amount = amount + 1 WHERE journal_id = :j", "", j=jid)
    _must_fail(url, "DELETE FROM ledger_entries WHERE journal_id = :j", "", j=jid)
    enabled = cs.q(url, "SELECT tgname, tgenabled FROM pg_trigger WHERE tgrelid = 'ledger_entries'::regclass AND NOT tgisinternal")
    assert {r[0] for r in enabled} >= {"prevent_ledger_update", "prevent_ledger_delete"} and all(r[1] == "O" for r in enabled)
    assert chain_ok(cs.evidence(url, user, key, (a, b)))


def test_H_the_migration_is_additive_idempotent_and_leaves_existing_rows_null(url):
    """Applied inside a rolled-back transaction to a scratch table in a scratch schema (nothing real is touched)."""
    sql = (cs.ROOT / "migrations" / "026_journal_request_hash.sql").read_text(encoding="utf-8")
    db = cs.session(url)
    try:
        conn = db.connection()
        conn.exec_driver_sql("CREATE SCHEMA scratch_026")
        conn.exec_driver_sql("SET LOCAL search_path = scratch_026, public")
        conn.exec_driver_sql("CREATE TABLE journal_transactions (journal_id int PRIMARY KEY, status text DEFAULT 'DRAFT')")
        conn.exec_driver_sql("INSERT INTO journal_transactions (journal_id) VALUES (1), (2)")
        conn.exec_driver_sql(sql)
        conn.exec_driver_sql(sql)                                               # idempotent: a second run changes nothing
        assert conn.exec_driver_sql("SELECT count(*) FROM journal_transactions WHERE request_hash IS NULL").scalar() == 2
        conn.exec_driver_sql("INSERT INTO journal_transactions (journal_id, request_hash) VALUES (3, repeat('a', 64))")
        with pytest.raises(Exception) as bad:
            with conn.begin_nested():
                conn.exec_driver_sql("INSERT INTO journal_transactions (journal_id, request_hash) VALUES (4, 'XYZ')")
        assert "ck_journal_request_hash_format" in str(bad.value)
        for stmt in ("UPDATE journal_transactions SET request_hash = repeat('b', 64) WHERE journal_id = 3",
                     "UPDATE journal_transactions SET request_hash = NULL WHERE journal_id = 3",
                     "UPDATE journal_transactions SET request_hash = repeat('c', 64) WHERE journal_id = 1"):
            with pytest.raises(Exception) as ex:
                with conn.begin_nested():
                    conn.exec_driver_sql(stmt)
            assert "write-once" in str(ex.value)
        conn.exec_driver_sql("UPDATE journal_transactions SET status = 'POSTED' WHERE journal_id IN (1, 3)")
        assert conn.exec_driver_sql("SELECT count(*) FROM journal_transactions WHERE request_hash IS NULL").scalar() == 2
    finally:
        db.rollback()
        db.close()
    assert cs.scalar(url, "SELECT count(*) FROM pg_namespace WHERE nspname = 'scratch_026'") == 0


# ============================================================ follow-up defects (review of f838602)
def idem_rows(url, user, key):
    return cs.q(url, "SELECT status FROM idempotency_keys WHERE user_id = :u AND idempotency_key = :k", u=user, k=key)


# ---- defect 1: a changed retry against a LEGACY (NULL-hash) journal must not leave an idempotency row behind
def test_legacy_conflict_persists_no_row_and_the_original_can_recover_immediately(url, wd):
    user, key, a, biller, ref, body = _bill_setup(url, wd)
    killed = crash_after_commit(url, wd, user, key, body, (a,), flags=("--legacy-null-hash",))
    original = killed["journals"][0]["journal_id"]
    before = journal_snapshot(url, original)

    for _ in range(2):
        # IdempotencyConflictError path: the entries differ, post_transaction raises.
        kind, err, _w = retry(url, wd, user, key, cs.bill_body(a, biller, ref, "999.00"))
        assert (kind, err["status"], err["error_type"]) == ("APIERROR", 409, "IDEMPOTENCY_CONFLICT"), (kind, err)
        assert idem_rows(url, user, key) == []                                  # no FAILED / PROCESSING / COMPLETED row
        mid = cs.evidence(url, user, key, (a,))
        assert mid["ledger_entries_total"] == killed["ledger_entries_total"] and mid["balances"] == killed["balances"]
        assert journal_snapshot(url, original) == before and stored_hash(url, original) is None

    kind, res, _w = retry(url, wd, user, key, body)                             # the ORIGINAL request, same key, right away
    assert (kind, res["status"], res["replayed"], res["journal_id"]) == ("RESULT", 200, True, original), (kind, res)
    after = cs.evidence(url, user, key, (a,))
    assert [r["status"] for r in after["idempotency_rows"]] == ["COMPLETED"] and len(after["journals"]) == 1
    assert after["ledger_entries_total"] == killed["ledger_entries_total"] and chain_ok(after)
    assert journal_snapshot(url, original) == before and stored_hash(url, original) is None


def test_legacy_build_rejection_persists_no_row_and_the_original_can_recover_immediately(url, wd):
    user, key, a, biller, ref, body = _bill_setup(url, wd)
    killed = crash_after_commit(url, wd, user, key, body, (a,), flags=("--legacy-null-hash",))
    original = killed["journals"][0]["journal_id"]
    before = journal_snapshot(url, original)

    changed = cs.bill_body(a, f"NO-SUCH-{uuid.uuid4().hex[:8]}", ref, "250.00")  # handler.build rejects it (unknown biller)
    kind, err, _w = retry(url, wd, user, key, changed)
    assert kind == "APIERROR" and err["status"] in (404, 409, 422), (kind, err)  # the handler's own error is returned
    assert idem_rows(url, user, key) == []                                       # ... and NOTHING is stored
    assert journal_snapshot(url, original) == before
    assert cs.evidence(url, user, key, (a,))["ledger_entries_total"] == killed["ledger_entries_total"]

    kind, res, _w = retry(url, wd, user, key, body)
    assert (kind, res["status"], res["replayed"], res["journal_id"]) == ("RESULT", 200, True, original), (kind, res)
    after = cs.evidence(url, user, key, (a,))
    assert len(after["journals"]) == 1 and [r["status"] for r in after["idempotency_rows"]] == ["COMPLETED"]
    assert after["balances"] == {a: "750.0000"} and journal_snapshot(url, original) == before


def test_normal_failure_handling_outside_the_legacy_branch_is_unchanged(url, wd):
    """A rejected NEW request (no journal exists) is still stored as FAILED and can be retried with the same body."""
    user = uid()
    a = funded(url, wd, user, "10.00")
    b = cs.make_wallet(url, f"{user}-r")
    key, body = f"k-{uuid.uuid4().hex[:12]}", cs.p2p_body(a, b, "500.00")        # more than the balance
    kind, err, _w = retry(url, wd, user, key, body)
    assert kind == "APIERROR" and err["status"] == 422, (kind, err)
    assert [r[0] for r in idem_rows(url, user, key)] == ["FAILED"]


# ---- defect 2: adoption verifies ownership and type
def test_matching_owner_and_type_is_adoptable_and_anything_else_is_not():
    from src.services.transaction_executor import _same_owner_and_type as ok
    assert ok("U1", "P2P_TRANSFER", "U1", "P2P_TRANSFER")
    assert ok("U1", "P2P_TRANSFER", "  U1 ", "P2P_TRANSFER")                    # created_by is stored stripped
    assert not ok("U2", "P2P_TRANSFER", "U1", "P2P_TRANSFER")                   # other owner
    assert not ok("U1", "BILL_PAYMENT", "U1", "P2P_TRANSFER")                   # other type
    assert not ok("U1:x", "P2P_TRANSFER", "U1", "P2P_TRANSFER")                 # prefix of an owner is not the owner


def test_colon_collision_never_discloses_another_users_journal(url, wd):
    """Victim 'V' + key 'b:c' (accepted by an older version) and attacker 'V:b' + key 'c' share the ledger key 'V:b:c:g1'
    and an identical body, hence an identical request hash. Before the fix the attacker was handed the victim's journal."""
    user, _key, a, b, body = p2p_setup(url, wd)
    victim_key = "b:c"
    kind, res, _w = retry(url, wd, user, victim_key, body, flags=("--allow-colon-key",))   # emulates the older client
    assert (kind, res["status"]) == ("RESULT", 201), (kind, res)
    original = res["journal_id"]
    before = journal_snapshot(url, original)
    total = cs.evidence(url, user, victim_key, (a, b))

    attacker = f"{user}:b"
    for flags in ((), ("--allow-colon-key",)):
        kind, err, w = retry(url, wd, attacker, "c", body, flags)
        assert (kind, err["status"], err["error_type"]) == ("APIERROR", 409, "IDEMPOTENCY_CONFLICT"), (kind, err)
        assert original not in " ".join(w.log)                                   # no journal id / data reaches the other user
        assert idem_rows(url, attacker, "c") == []                               # nothing persisted for the attacker
    after = cs.evidence(url, user, victim_key, (a, b))
    assert after["ledger_entries_total"] == total["ledger_entries_total"] and after["balances"] == total["balances"]
    assert journal_snapshot(url, original) == before and chain_ok(after)
    kind, again, _w = retry(url, wd, user, victim_key, body, flags=("--allow-colon-key",))   # the owner still replays
    assert (kind, again["status"], again["replayed"], again["journal_id"]) == ("RESULT", 200, True, original)


def test_a_client_key_containing_a_colon_is_rejected_at_the_boundary(url, wd):
    user, _key, a, b, body = p2p_setup(url, wd)
    before = cs.evidence(url, user, "x:y", (a, b))
    kind, err, _w = retry(url, wd, user, "x:y", body)
    assert (kind, err["status"]) == ("APIERROR", 400), (kind, err)
    after = cs.evidence(url, user, "x:y", (a, b))
    assert idem_rows(url, user, "x:y") == [] and after["ledger_entries_total"] == before["ledger_entries_total"]
    kind, ok, _w = retry(url, wd, f"ADMIN:{uuid.uuid4().hex[:6]}", f"k-{uuid.uuid4().hex[:8]}", body)   # ':' in the USER id stays legal
    assert kind == "RESULT" or ok["status"] != 400                               # never rejected by the key rule


def test_a_foreign_owner_cannot_adopt_a_hashed_journal_after_a_crash(url, wd):
    """Crash variant: the victim's journal committed without a row; another user's identical request must not adopt it."""
    user, key, a, b, body = p2p_setup(url, wd)
    killed = crash_after_commit(url, wd, user, key, body, (a, b))
    original = killed["journals"][0]["journal_id"]
    # Same ledger key only reachable through the colon collision: user "<user>:<key>" cannot be built without a colon key,
    # so emulate it by giving the other user the colon-free key and the victim's id as a prefix is covered above. Here the
    # direct check: the victim itself is still recovered, and an unrelated user with the same key gets its OWN ledger key.
    other = uid()
    kind, res, _w = retry(url, wd, other, key, body)
    assert kind == "APIERROR" and res["status"] != 201                           # not the owner of the wallets: no posting
    assert cs.evidence(url, user, key, (a, b))["ledger_entries_total"] == killed["ledger_entries_total"]
    kind, res, _w = retry(url, wd, user, key, body, NO_BUILD)
    assert (kind, res["status"], res["replayed"], res["journal_id"]) == ("RESULT", 200, True, original)
