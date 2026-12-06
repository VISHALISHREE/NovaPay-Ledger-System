"""P1 Step 2 Stage 5 follow-up: durable audit of operator retries (migration 025, job_run_events).

Unique job names per test (no cleanup needed; job_run_events is append-only by trigger and is never deleted here).
Nothing in this file touches the ledger; one test records a cheap ledger fingerprint to prove that.
"""

import os
import re
import subprocess
import sys
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import text

import app.services.scheduled_jobs as jobs
from app.database import SessionLocal
from app.services import scheduler_service as svc
from app.services.scheduler_service import claim, operator_events, run_job

_here = Path(__file__).resolve()
ROOT = next(p for p in (_here.parents[2], _here.parents[1]) if (p / "migrations").is_dir())
M024 = ROOT / "migrations" / "024_create_job_runs.sql"
M025 = ROOT / "migrations" / "025_job_run_events.sql"

D0 = date(2032, 5, 10)
T0 = datetime(2032, 5, 10, 23, 56, tzinfo=timezone.utc)


def _job():
    return f"t6_{uuid.uuid4().hex[:12]}"


class Finding(svc.TerminalJobFailure):
    pass


def failing(msg):
    def fn(db, c):
        raise Finding(msg)
    return fn


def _events(job, d=None):
    db = SessionLocal()
    try:
        return operator_events(db, job, d)
    finally:
        db.close()


def _run(job, d=D0):
    db = SessionLocal()
    try:
        return db.execute(text("SELECT status, attempts, error, result, claimed_by, next_retry_at FROM job_runs "
                               "WHERE job_name = :j AND run_date = :d"), {"j": job, "d": d}).one()
    finally:
        db.close()


def _ledger_marker():
    db = SessionLocal()
    try:
        return tuple(db.execute(text("SELECT count(*), max(chain_position), "
                                     "(SELECT last_hash FROM ledger_chain_state WHERE id = 1) FROM ledger_entries")).one())
    finally:
        db.close()


# ------------------------------------------------------------------ 1. reason persisted and retrievable
def test_supplied_reason_is_persisted_and_retrievable():
    job = _job()
    assert run_job(job, D0, failing("finding A: 2 hashes differ"), now=T0).status == "FAILED"
    out = run_job(job, D0, lambda db, c: {"ok": 1}, now=T0 + timedelta(minutes=10), operator="alice",
                  reason_text="  Investigated ticket OPS-123; restored from backup  ")
    assert out.status == "SUCCEEDED"
    [ev] = _events(job, D0)
    assert ev["reason"] == "Investigated ticket OPS-123; restored from backup"        # stored trimmed
    assert (ev["job_name"], ev["run_date"], ev["event_type"]) == (job, D0, "OPERATOR_RETRY")
    db = SessionLocal()                                                              # also visible directly in SQL
    try:
        raw = db.execute(text("SELECT reason, operator FROM job_run_events WHERE job_name = :j"), {"j": job}).one()
    finally:
        db.close()
    assert tuple(raw) == ("Investigated ticket OPS-123; restored from backup", "alice")


# ------------------------------------------------------------------ 2. operator and attempt association
def test_each_retry_is_tied_to_its_operator_attempt_and_the_failure_it_replaced():
    job = _job()
    run_job(job, D0, failing("failure ONE"), now=T0)                                       # attempt 1 (automatic)
    run_job(job, D0, failing("failure TWO"), now=T0 + timedelta(minutes=5), operator="alice",
            reason_text="first look")                                                       # attempt 2 (operator)
    ok = run_job(job, D0, lambda db, c: {"ok": 1}, now=T0 + timedelta(minutes=9), operator="bob",
                 reason_text="fixed the source data")                                       # attempt 3 (operator)
    assert (ok.status, ok.attempts) == ("SUCCEEDED", 3)

    first, second = _events(job, D0)
    assert (first["attempt"], first["operator"], first["reason"]) == (2, "alice", "first look")
    assert (first["previous_status"], first["previous_attempts"]) == ("FAILED", 1)
    assert first["previous_error"].endswith("failure ONE")
    assert (second["attempt"], second["operator"], second["reason"]) == (3, "bob", "fixed the source data")
    assert (second["previous_status"], second["previous_attempts"]) == ("FAILED", 2)
    assert second["previous_error"].endswith("failure TWO")
    assert first["created_at"] <= second["created_at"]
    run = _run(job)
    assert (run.status, run.attempts, run.claimed_by) == ("SUCCEEDED", 3, "operator:bob")
    assert run.result["previous_error"].endswith("failure TWO")                             # job_runs keeps the latest


def test_events_are_scoped_to_their_own_job_and_run_date():
    a, b = _job(), _job()
    run_job(a, D0, failing("a-fail"), now=T0)
    run_job(b, D0, failing("b-fail"), now=T0)
    run_job(a, D0, failing("a-again"), now=T0 + timedelta(minutes=2), operator="alice", reason_text="for A")
    other_day = D0 + timedelta(days=1)
    run_job(a, other_day, failing("a-day2"), now=T0 + timedelta(days=1))
    run_job(a, other_day, failing("a-day2-again"), now=T0 + timedelta(days=1, minutes=2), operator="zed")
    assert [e["operator"] for e in _events(a, D0)] == ["alice"]
    assert [e["operator"] for e in _events(a, other_day)] == ["zed"]
    assert [e["operator"] for e in _events(a)] == ["alice", "zed"]        # whole job, both dates
    assert _events(b) == []                                               # a different job has no events


# ------------------------------------------------------------------ 3. retry without a reason (documented policy)
@pytest.mark.parametrize("reason", [None, "", "   ", "\n\t"])
def test_retry_without_a_reason_is_allowed_audited_and_stores_null(reason):
    job = _job()
    run_job(job, D0, failing("needs a human"), now=T0)
    out = run_job(job, D0, lambda db, c: {"ok": 1}, now=T0 + timedelta(minutes=3), operator="carol",
                  reason_text=reason)
    assert out.status == "SUCCEEDED"
    [ev] = _events(job)
    assert ev["reason"] is None and ev["operator"] == "carol" and ev["attempt"] == 2
    assert ev["previous_error"].endswith("needs a human")                  # still audited with the replaced failure


def test_overlong_reason_is_rejected_without_taking_over_the_run():
    job = _job()
    run_job(job, D0, failing("finding"), now=T0)
    with pytest.raises(ValueError, match="too long"):
        run_job(job, D0, lambda db, c: {"ok": 1}, now=T0 + timedelta(minutes=3), operator="dan",
                reason_text="x" * (svc.REASON_MAX + 1))
    run = _run(job)
    assert (run.status, run.attempts) == ("FAILED", 1) and _events(job) == []     # nothing changed
    ok = run_job(job, D0, lambda db, c: {}, now=T0 + timedelta(minutes=4), operator="dan",
                 reason_text="x" * svc.REASON_MAX)                                # exactly the limit is accepted
    assert ok.status == "SUCCEEDED" and len(_events(job)[0]["reason"]) == svc.REASON_MAX


@pytest.mark.parametrize("operator", ["", "   "])
def test_blank_operator_is_rejected_and_nothing_is_recorded(operator):
    job = _job()
    run_job(job, D0, failing("finding"), now=T0)
    with pytest.raises(ValueError, match="operator"):
        run_job(job, D0, lambda db, c: {}, now=T0 + timedelta(minutes=3), operator=operator, reason_text="r")
    assert _run(job).status == "FAILED" and _events(job) == []


# ------------------------------------------------------------------ 4. a failed operator retry keeps its audit record
def test_failed_operator_retry_retains_its_audit_record_and_the_previous_failure():
    job = _job()
    run_job(job, D0, failing("original finding"), now=T0)
    out = run_job(job, D0, failing("still broken after my fix"), now=T0 + timedelta(minutes=20),
                  operator="erin", reason_text="re-checked after replacing the disk")
    assert out.status == "FAILED" and out.attempts == 2
    run = _run(job)
    assert run.status == "FAILED" and run.error.endswith("still broken after my fix") and run.next_retry_at is None
    [ev] = _events(job)
    assert (ev["attempt"], ev["operator"], ev["reason"]) == (2, "erin", "re-checked after replacing the disk")
    assert ev["previous_error"].endswith("original finding")                 # the first failure is not lost
    # and the run is still terminal: only another explicit operator retry can proceed
    assert run_job(job, D0, lambda db, c: {}, now=T0 + timedelta(days=1)).status == "SKIPPED"


# ------------------------------------------------------------------ 5. what must NOT create audit rows
def test_automatic_attempts_and_refused_operator_claims_write_no_events():
    job = _job()
    flaky = {"n": 0}

    def fn(db, c):
        flaky["n"] += 1
        if flaky["n"] == 1:
            raise ConnectionError("transient")
        return {"ok": 1}
    run_job(job, D0, fn, now=T0)                                                                  # automatic fail
    run_job(job, D0, fn, now=T0 + timedelta(seconds=svc.backoff_seconds(1) + 1))                  # automatic retry ok
    assert _run(job).status == "SUCCEEDED" and _events(job) == []
    before = _run(job)
    # an operator may not override a SUCCEEDED run: refused, nothing written, run untouched
    assert run_job(job, D0, fn, now=T0 + timedelta(hours=1), operator="frank", reason_text="why not").status == "SKIPPED"
    assert _events(job) == [] and tuple(_run(job)) == tuple(before)


def test_operator_cannot_audit_over_a_live_running_claim():
    job = _job()
    db = SessionLocal()
    try:
        assert claim(db, job, D0, worker="w1", now=T0)
        assert claim(db, job, D0, now=T0 + timedelta(seconds=5), operator="gina", reason_text="impatient") is None
    finally:
        db.close()
    assert _events(job) == [] and _run(job).status == "RUNNING"


def test_audit_rows_never_touch_the_ledger():
    before = _ledger_marker()
    job = _job()
    run_job(job, D0, failing("f"), now=T0)
    run_job(job, D0, lambda db, c: {}, now=T0 + timedelta(minutes=1), operator="hal", reason_text="r")
    assert _ledger_marker() == before


# ------------------------------------------------------------------ the audit trail is append-only
def test_audit_rows_cannot_be_updated_or_deleted():
    job = _job()
    run_job(job, D0, failing("f"), now=T0)
    run_job(job, D0, lambda db, c: {}, now=T0 + timedelta(minutes=1), operator="ivy", reason_text="original")
    db = SessionLocal()
    try:
        for stmt in ("UPDATE job_run_events SET reason = 'rewritten' WHERE job_name = :j",
                     "UPDATE job_run_events SET operator = 'someone else' WHERE job_name = :j",
                     "DELETE FROM job_run_events WHERE job_name = :j"):
            with pytest.raises(Exception) as exc:
                db.execute(text(stmt), {"j": job})
            assert "append-only" in str(exc.value), stmt
            db.rollback()
    finally:
        db.close()
    assert _events(job)[0]["reason"] == "original" and _events(job)[0]["operator"] == "ivy"


def test_table_constraints_reject_inconsistent_rows():
    job = _job()
    run_job(job, D0, failing("f"), now=T0)
    bad = [
        "INSERT INTO job_run_events (job_name, run_date, attempt, event_type, operator, previous_status, previous_attempts) "
        "VALUES (:j, :d, 1, 'OPERATOR_RETRY', 'x', 'FAILED', 0)",                                  # attempt must be >= 2
        "INSERT INTO job_run_events (job_name, run_date, attempt, event_type, operator, previous_status, previous_attempts) "
        "VALUES (:j, :d, 2, 'SOMETHING', 'x', 'FAILED', 1)",                                       # unknown event type
        "INSERT INTO job_run_events (job_name, run_date, attempt, event_type, operator, previous_status, previous_attempts) "
        "VALUES (:j, :d, 2, 'OPERATOR_RETRY', '  ', 'FAILED', 1)",                                 # blank operator
        "INSERT INTO job_run_events (job_name, run_date, attempt, event_type, operator, reason, previous_status, previous_attempts) "
        "VALUES (:j, :d, 2, 'OPERATOR_RETRY', 'x', '  ', 'FAILED', 1)",                            # blank reason (must be NULL)
        "INSERT INTO job_run_events (job_name, run_date, attempt, event_type, operator, previous_status, previous_attempts) "
        "VALUES ('no_such_job', :d, 2, 'OPERATOR_RETRY', 'x', 'FAILED', 1)",                       # no such run (FK)
    ]
    db = SessionLocal()
    try:
        for stmt in bad:
            with pytest.raises(Exception):
                db.execute(text(stmt), {"j": job, "d": D0})
            db.rollback()
    finally:
        db.close()
    assert _events(job) == []


def test_the_same_attempt_cannot_be_recorded_twice():
    job = _job()
    run_job(job, D0, failing("f"), now=T0)
    run_job(job, D0, failing("g"), now=T0 + timedelta(minutes=1), operator="jon", reason_text="one")
    db = SessionLocal()
    try:
        with pytest.raises(Exception):
            db.execute(text("INSERT INTO job_run_events (job_name, run_date, attempt, event_type, operator, "
                            "previous_status, previous_attempts) VALUES (:j, :d, 2, 'OPERATOR_RETRY', 'x', 'FAILED', 1)"),
                       {"j": job, "d": D0})
    finally:
        db.rollback()
        db.close()
    assert len(_events(job)) == 1


# ------------------------------------------------------------------ CLI: history and argument validation
def _cli(*args):
    script = next(p / "scripts" / "scheduler.py" for p in _here.parents if (p / "scripts" / "scheduler.py").is_file())
    return subprocess.run([sys.executable, str(script), *args], capture_output=True, text=True,
                          env={**os.environ}, timeout=120)


def test_history_cli_prints_the_audit_trail():
    job = _job()
    run_job(job, D0, failing("cli finding"), now=T0)
    run_job(job, D0, lambda db, c: {}, now=T0 + timedelta(minutes=1), operator="kim", reason_text="because of CLI test")
    out = _cli("history", job, "--date", D0.isoformat())
    assert out.returncode == 0, out.stderr
    line = out.stdout.strip().splitlines()[-1]
    assert "attempt=2" in line and "by=kim" in line and "because of CLI test" in line and "cli finding" in line


def test_retry_cli_rejects_an_overlong_reason_before_touching_anything():
    out = _cli("retry", jobs.EOD_JOB, "--date", "2032-01-01", "--operator", "lee", "--reason", "x" * 1001)
    assert out.returncode == 2 and "too long" in out.stderr
    assert _events(jobs.EOD_JOB, date(2032, 1, 1)) == []


# ------------------------------------------------------------------ migration 025 on a scratch schema
def test_migration_025_is_idempotent_and_rolls_back_on_scratch_schema():
    sql = M025.read_text(encoding="utf-8")
    db = SessionLocal()
    conn = db.connection()
    try:
        conn.exec_driver_sql("CREATE SCHEMA scratch_p1_s6")
        conn.exec_driver_sql("SET LOCAL search_path TO scratch_p1_s6")
        conn.exec_driver_sql(M024.read_text(encoding="utf-8"))
        conn.exec_driver_sql(sql)
        conn.exec_driver_sql(sql)                                      # second apply is a no-op
        assert conn.exec_driver_sql("SELECT to_regclass('scratch_p1_s6.job_run_events') IS NOT NULL").scalar()
        assert conn.exec_driver_sql("SELECT count(*) FROM pg_trigger WHERE tgrelid = 'job_run_events'::regclass "
                                    "AND NOT tgisinternal").scalar() == 2
        rb = [l[2:].strip() for l in sql.splitlines() if re.match(r"--   DROP ", l)]
        assert len(rb) == 2, rb
        for stmt in rb:
            conn.exec_driver_sql(stmt)
        assert not conn.exec_driver_sql("SELECT to_regclass('scratch_p1_s6.job_run_events') IS NOT NULL").scalar()
        conn.exec_driver_sql(sql)                                      # and it re-applies
    finally:
        db.rollback()
        db.close()
    check = SessionLocal()
    try:
        assert check.execute(text("SELECT count(*) FROM pg_namespace WHERE nspname = 'scratch_p1_s6'")).scalar_one() == 0
        assert check.execute(text("SELECT to_regclass('public.job_run_events') IS NOT NULL")).scalar_one()
    finally:
        check.close()


def test_migration_025_touches_no_ledger_object():
    body = "\n".join(l for l in M025.read_text(encoding="utf-8").splitlines() if not l.lstrip().startswith("--"))
    assert not re.search(r"\b(ledger_entries|journal_transactions|ledger_chain_state)\b", body, re.I)
    assert not re.search(r"\b(truncate|delete\s+from|disable\s+trigger)\b", body, re.I)
