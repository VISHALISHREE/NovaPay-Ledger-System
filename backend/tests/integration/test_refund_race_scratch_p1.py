"""P1: Case Study 4 (PDF p.40): the concurrent-refund race, reproduced on SCRATCH tables only.

What this proves and what it does not
-------------------------------------
* It reproduces the *vulnerable pattern* (check "already refunded?", then insert) on two throw-away
  tables and shows the over-refund, then shows two controls that prevent it: pessimistic locking
  (`SELECT ... FOR UPDATE`) and SERIALIZABLE isolation with retry on SQLSTATE 40001.
* It does NOT exercise NovaPay's refund handlers: they cannot be run "without controls" without
  changing application code. The controlled production path is covered by
  test_refunds.py::test_concurrent_double_refund_results_in_exactly_one and siblings.

Safety: the tables are named `scratch_p1_*_<random>`; they are created and dropped by this module
only (exact names, asserted), live in the test database next to - never touching - ledger tables,
and the ledger, hash chain and triggers are not involved at all.
"""

import threading
import time
import uuid
from decimal import Decimal

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.database import engine

WINDOW = 0.3            # seconds between the check and the insert: makes the race deterministic
ORIGINAL = Decimal("5000.0000")


@pytest.fixture
def scratch():
    suffix = uuid.uuid4().hex[:10]
    pay, ref = f"scratch_p1_pay_{suffix}", f"scratch_p1_ref_{suffix}"
    assert pay.startswith("scratch_p1_") and ref.startswith("scratch_p1_")
    with engine.begin() as c:
        c.execute(text(f"CREATE TABLE {pay} (id int PRIMARY KEY, amount numeric(19,4) NOT NULL)"))
        c.execute(text(f"CREATE TABLE {ref} (id serial PRIMARY KEY, payment_id int NOT NULL, "
                       f"amount numeric(19,4) NOT NULL)"))
        c.execute(text(f"INSERT INTO {pay} VALUES (1, :a)"), {"a": ORIGINAL})
    try:
        yield pay, ref
    finally:
        with engine.begin() as c:                      # only the two tables created above
            c.execute(text(f"DROP TABLE IF EXISTS {ref}"))
            c.execute(text(f"DROP TABLE IF EXISTS {pay}"))


def _refunded(ref):
    with engine.connect() as c:
        return c.execute(text(f"SELECT COALESCE(SUM(amount), 0) FROM {ref} WHERE payment_id = 1")).scalar_one()


def _attempt(conn, pay, ref, amount, lock=False):
    """One refund request. Returns 'REFUNDED' or 'REJECTED'. The caller owns the transaction."""
    if lock:
        original = conn.execute(text(f"SELECT amount FROM {pay} WHERE id = 1 FOR UPDATE")).scalar_one()
    else:
        original = conn.execute(text(f"SELECT amount FROM {pay} WHERE id = 1")).scalar_one()
    already = conn.execute(text(f"SELECT COALESCE(SUM(amount), 0) FROM {ref} WHERE payment_id = 1")).scalar_one()
    if already + amount > original:                    # the application-level rule
        return "REJECTED"
    time.sleep(WINDOW)                                 # widen the check-then-act window
    conn.execute(text(f"INSERT INTO {ref} (payment_id, amount) VALUES (1, :a)"), {"a": amount})
    return "REFUNDED"


def _run(strategy, pay, ref, amounts):
    """Fire all requests at once; return (outcomes, serialization_failures)."""
    barrier = threading.Barrier(len(amounts))
    outcomes, failures, lock = [], [], threading.Lock()

    def worker(amount):
        barrier.wait(10)
        for attempt in range(6):
            conn = engine.connect()
            try:
                if strategy == "serializable":
                    conn = conn.execution_options(isolation_level="SERIALIZABLE")
                outcome = _attempt(conn, pay, ref, amount, lock=(strategy == "locking"))
                conn.commit()
                with lock:
                    outcomes.append(outcome)
                return
            except DBAPIError as exc:
                conn.rollback()
                if getattr(exc.orig, "sqlstate", None) == "40001":      # serialization_failure
                    with lock:
                        failures.append(1)
                    continue                                              # retry the whole request
                raise
            finally:
                conn.close()
        raise AssertionError("retry budget exhausted")

    threads = [threading.Thread(target=worker, args=(a,)) for a in amounts]
    [t.start() for t in threads]
    [t.join(60) for t in threads]
    assert all(not t.is_alive() for t in threads), "a worker hung"
    return outcomes, len(failures)


def test_without_controls_two_concurrent_full_refunds_both_succeed_the_vulnerability(scratch):
    pay, ref = scratch
    outcomes, _ = _run("naive", pay, ref, [ORIGINAL, ORIGINAL])
    assert outcomes.count("REFUNDED") == 2
    assert _refunded(ref) == 2 * ORIGINAL                # INR 10,000 refunded against INR 5,000


def test_without_controls_concurrent_partial_refunds_exceed_the_original(scratch):
    pay, ref = scratch
    outcomes, _ = _run("naive", pay, ref, [Decimal("2000")] * 3)
    assert outcomes.count("REFUNDED") == 3
    assert _refunded(ref) == Decimal("6000.0000") > ORIGINAL


def test_pessimistic_locking_allows_exactly_one_full_refund(scratch):
    pay, ref = scratch
    outcomes, _ = _run("locking", pay, ref, [ORIGINAL, ORIGINAL])
    assert sorted(outcomes) == ["REFUNDED", "REJECTED"]
    assert _refunded(ref) == ORIGINAL


def test_pessimistic_locking_caps_concurrent_partial_refunds_at_the_original(scratch):
    pay, ref = scratch
    outcomes, _ = _run("locking", pay, ref, [Decimal("2000")] * 3)
    assert sorted(outcomes) == ["REFUNDED", "REFUNDED", "REJECTED"]
    assert _refunded(ref) == Decimal("4000.0000") <= ORIGINAL


def test_serializable_isolation_with_retry_allows_exactly_one_full_refund(scratch):
    pay, ref = scratch
    outcomes, serialization_failures = _run("serializable", pay, ref, [ORIGINAL, ORIGINAL])
    assert serialization_failures >= 1                   # the database aborted the loser (SQLSTATE 40001)
    assert sorted(outcomes) == ["REFUNDED", "REJECTED"]  # ... and the retry then saw the committed refund
    assert _refunded(ref) == ORIGINAL


def test_total_refunded_is_derived_from_rows_never_a_stored_counter(scratch):
    """The 'refund ledger' idea: the cap is computed from immutable rows with one aggregate query."""
    pay, ref = scratch
    with engine.begin() as c:
        for a in ("1000", "250.50", "749.50"):
            c.execute(text(f"INSERT INTO {ref} (payment_id, amount) VALUES (1, :a)"), {"a": a})
    assert _refunded(ref) == Decimal("2000.0000")
    with engine.connect() as c:
        remaining = c.execute(text(f"""
            SELECT p.amount - COALESCE(SUM(r.amount), 0)
            FROM {pay} p LEFT JOIN {ref} r ON r.payment_id = p.id
            WHERE p.id = 1 GROUP BY p.amount""")).scalar_one()
    assert remaining == Decimal("3000.0000")
