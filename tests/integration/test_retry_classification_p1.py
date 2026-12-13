"""P1 Step 2: explicit allow-list for transient scheduler failures (ADR-008).

Only OperationalError, InterfaceError, ConnectionError, TimeoutError and JobBusy are retried automatically.
Everything else, every unexpected exception included, is terminal. Unique job names per test; nothing touches the ledger.
"""

import json
import logging
import uuid
from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import text
from sqlalchemy.exc import InterfaceError, OperationalError

import src.services.scheduled_jobs as jobs
from src.database import SessionLocal
from src.services import scheduler_service as svc
from src.services.scheduler_service import operator_events, run_job

D0 = date(2033, 3, 14)
T0 = datetime(2033, 3, 14, 12, 0, tzinfo=timezone.utc)


def _job():
    return f"t7_{uuid.uuid4().hex[:12]}"


def _row(job, d=D0):
    db = SessionLocal()
    try:
        return db.execute(text("SELECT status, attempts, error, next_retry_at, claimed_by FROM job_runs "
                               "WHERE job_name = :j AND run_date = :d"), {"j": job, "d": d}).one()
    finally:
        db.close()


def _events(job):
    db = SessionLocal()
    try:
        return operator_events(db, job)
    finally:
        db.close()


def raiser(exc_factory, times=10**6):
    state = {"n": 0}

    def fn(db, c):
        state["n"] += 1
        if state["n"] <= times:
            raise exc_factory()
        return {"ok": True}
    fn.state = state
    return fn


TRANSIENT = {
    "OperationalError": lambda: OperationalError("SELECT 1", {}, Exception("server closed the connection")),
    "InterfaceError": lambda: InterfaceError("SELECT 1", {}, Exception("connection already closed")),
    "ConnectionError": lambda: ConnectionError("reset by peer"),
    "TimeoutError": lambda: TimeoutError("timed out"),
    "JobBusy": lambda: jobs.JobBusy("already running"),
}
UNEXPECTED = {
    "ValueError": lambda: ValueError("bad value"),
    "TypeError": lambda: TypeError("bad type"),
    "KeyError": lambda: KeyError("k"),
    "RuntimeError": lambda: RuntimeError("bug"),
    "Exception": lambda: Exception("generic"),
}
BUSINESS = {
    "TrialBalanceUnbalanced": lambda: jobs.TrialBalanceUnbalanced("EUR out of balance by 1.00"),
    "ChainVerificationFailed": lambda: jobs.ChainVerificationFailed("1 failed check"),
}


# ------------------------------------------------------------------ the policy itself
def test_the_allow_list_is_exactly_the_approved_types():
    assert set(svc.TRANSIENT_EXCEPTIONS) == {OperationalError, InterfaceError, ConnectionError, TimeoutError,
                                             jobs.JobBusy}
    assert jobs.JobBusy is svc.JobBusy


@pytest.mark.parametrize("name", list(TRANSIENT))
def test_allow_listed_exceptions_are_not_terminal(name):
    assert svc.is_terminal(TRANSIENT[name]()) is False


@pytest.mark.parametrize("name", list(UNEXPECTED) + list(BUSINESS))
def test_everything_else_is_terminal(name):
    assert svc.is_terminal({**UNEXPECTED, **BUSINESS}[name]()) is True


def test_terminal_failures_stay_terminal_even_if_they_also_look_transient():
    class Hybrid(jobs.TrialBalanceUnbalanced, ConnectionError):
        pass

    class Widened(svc.TerminalJobFailure, TimeoutError):
        pass
    assert svc.is_terminal(Hybrid("x")) and svc.is_terminal(Widened("x"))
    # the two integrity exceptions remain TerminalJobFailure subclasses and are never in the allow-list
    for cls in (jobs.TrialBalanceUnbalanced, jobs.ChainVerificationFailed):
        assert issubclass(cls, svc.TerminalJobFailure)
        assert not issubclass(cls, svc.TRANSIENT_EXCEPTIONS)


# ------------------------------------------------------------------ behaviour through run_job
@pytest.mark.parametrize("name", list(TRANSIENT))
def test_each_transient_exception_retries_with_backoff_and_then_succeeds(name):
    job, fn = _job(), raiser(TRANSIENT[name], times=2)
    out = run_job(job, D0, fn, now=T0)
    assert out.status == "FAILED" and out.reason is None
    assert _row(job).next_retry_at == T0 + timedelta(seconds=svc.backoff_seconds(1))
    t1 = T0 + timedelta(seconds=svc.backoff_seconds(1) + 1)
    assert run_job(job, D0, fn, now=t1).status == "FAILED"
    assert _row(job).next_retry_at == t1 + timedelta(seconds=svc.backoff_seconds(2))
    assert run_job(job, D0, fn, now=t1 + timedelta(seconds=svc.backoff_seconds(2) + 1)).status == "SUCCEEDED"
    assert _row(job).attempts == 3


@pytest.mark.parametrize("name", list(TRANSIENT))
def test_transient_retries_stop_at_five_attempts(name):
    job, fn = _job(), raiser(TRANSIENT[name])
    now = T0
    for attempt in range(1, 6):
        assert run_job(job, D0, fn, now=now, max_attempts=5).status == "FAILED"
        row = _row(job)
        assert row.attempts == attempt
        if attempt < 5:
            assert row.next_retry_at is not None
            now = row.next_retry_at + timedelta(seconds=1)
    assert _row(job).next_retry_at is None                             # exhausted: operator required
    assert run_job(job, D0, fn, now=now + timedelta(days=1), max_attempts=5).status == "SKIPPED"
    assert fn.state["n"] == 5


@pytest.mark.parametrize("name", list(UNEXPECTED) + list(BUSINESS))
def test_terminal_exceptions_fail_immediately_with_no_retry_scheduled(name):
    job, fn = _job(), raiser({**UNEXPECTED, **BUSINESS}[name])
    out = run_job(job, D0, fn, now=T0)
    assert out.status == "FAILED" and out.reason == "terminal_operator_required" and out.attempts == 1
    row = _row(job)
    assert (row.status, row.attempts, row.next_retry_at) == ("FAILED", 1, None) and name in row.error
    # not retried however long we wait
    assert run_job(job, D0, fn, now=T0 + timedelta(days=3)).status == "SKIPPED"
    assert fn.state["n"] == 1


def test_unexpected_errors_are_not_retried_on_later_scheduler_ticks(monkeypatch):
    name = _job()
    fn = raiser(lambda: TypeError("programming error"))
    monkeypatch.setitem(svc.REGISTRY, name, svc.JobSpec(name, "00:00", fn))
    t = datetime(2033, 3, 15, 1, 0, tzinfo=timezone.utc)
    assert [o.status for o in svc.tick(now=t, enabled=(name,))] == ["FAILED"]
    for minutes in (1, 5, 30, 60, 6 * 60):                                  # all on the same UTC date
        assert [o.status for o in svc.tick(now=t + timedelta(minutes=minutes), enabled=(name,))] == ["SKIPPED"]
    assert fn.state["n"] == 1
    assert _row(name, t.date()).next_retry_at is None


# ------------------------------------------------------------------ operator retry still works, and stays audited
def test_explicit_operator_retry_after_an_unexpected_error_works():
    job = _job()
    run_job(job, D0, raiser(lambda: ValueError("bug in job code")), now=T0)
    out = run_job(job, D0, lambda db, c: {"ok": True}, now=T0 + timedelta(minutes=5), operator="nina",
                  reason_text="deployed fix")
    assert out.status == "SUCCEEDED" and out.attempts == 2
    row = _row(job)
    assert (row.status, row.claimed_by) == ("SUCCEEDED", "operator:nina")
    [ev] = _events(job)
    assert (ev["operator"], ev["attempt"], ev["reason"]) == ("nina", 2, "deployed fix")
    assert "ValueError" in ev["previous_error"]


def test_failed_operator_retry_keeps_audit_record_and_correct_final_state():
    job = _job()
    run_job(job, D0, raiser(lambda: TypeError("first bug")), now=T0)
    out = run_job(job, D0, raiser(lambda: ValueError("second bug")), now=T0 + timedelta(minutes=5),
                  operator="omar", reason_text="tried a patch")
    assert out.status == "FAILED" and out.reason == "terminal_operator_required"
    row = _row(job)
    assert (row.status, row.attempts, row.next_retry_at, row.claimed_by) == ("FAILED", 2, None, "operator:omar")
    assert "ValueError: second bug" in row.error
    [ev] = _events(job)                                                 # the audit row survived the failure
    assert (ev["attempt"], ev["operator"], ev["reason"]) == (2, "omar", "tried a patch")
    assert (ev["previous_status"], ev["previous_attempts"]) == ("FAILED", 1)
    assert "TypeError: first bug" in ev["previous_error"]
    # a second operator retry is a new, separate audit record
    run_job(job, D0, lambda db, c: {}, now=T0 + timedelta(minutes=9), operator="pia", reason_text="fixed")
    assert [(e["attempt"], e["operator"]) for e in _events(job)] == [(2, "omar"), (3, "pia")]
    assert _row(job).status == "SUCCEEDED"


def test_a_failed_operator_retry_of_a_transient_error_may_back_off_again():
    # operator retries use the same classification: a transient failure inside one is retried automatically
    job = _job()
    run_job(job, D0, raiser(lambda: ValueError("bug")), now=T0)
    run_job(job, D0, raiser(lambda: ConnectionError("db down")), now=T0 + timedelta(minutes=1), operator="quin")
    row = _row(job)
    assert row.status == "FAILED" and row.next_retry_at is not None and len(_events(job)) == 1


# ------------------------------------------------------------------ structured logging keeps the full detail
def test_job_failed_log_carries_error_type_and_traceback(caplog):
    job = _job()

    def fn(db, c):
        raise ValueError("detail that must survive")
    with caplog.at_level(logging.INFO, logger="novapay.scheduler"):
        run_job(job, D0, fn, now=T0)
    events = [json.loads(r.getMessage()) for r in caplog.records if '"job_failed"' in r.getMessage()]
    [ev] = [e for e in events if e["job"] == job]
    assert ev["terminal"] is True and ev["attempts"] == 1
    assert ev["error"] == "ValueError: detail that must survive"
    assert ev["error_type"] == "builtins.ValueError"
    assert "Traceback (most recent call last)" in ev["traceback"] and "detail that must survive" in ev["traceback"]
