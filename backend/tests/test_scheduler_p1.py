"""P1 Step 2 Stage 4: job_runs (migration 024) and the duplicate-safe, retrying job runner.

Every test uses its own unique job name, so the persistent test database never collides and no cleanup
(DELETE) of job_runs is needed. Time is injected (`now=`), never slept. The migration test runs inside one
transaction in a throwaway schema and always ROLLBACKs. Nothing here posts to the ledger.
"""

import re
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.database import SessionLocal
from app.services import scheduler_service as svc
from app.services.scheduler_service import JobSpec, claim, run_job

_here = Path(__file__).resolve()
ROOT = next(p for p in (_here.parents[2], _here.parents[1]) if (p / "migrations").is_dir())
MIGRATION = ROOT / "migrations" / "024_create_job_runs.sql"

T0 = datetime(2030, 1, 15, 23, 56, tzinfo=timezone.utc)
D0 = date(2030, 1, 15)


def _job():
    return f"t_{uuid.uuid4().hex[:12]}"


def _row(job, d=D0):
    db = SessionLocal()
    try:
        return db.execute(text("SELECT status, attempts, mode, error, result, next_retry_at, finished_at, claimed_by "
                               "FROM job_runs WHERE job_name = :j AND run_date = :d"), {"j": job, "d": d}).one()
    finally:
        db.close()


def _age(job, seconds, d=D0):
    """Make a RUNNING row look abandoned (bookkeeping table only)."""
    db = SessionLocal()
    try:
        db.execute(text("UPDATE job_runs SET heartbeat_at = heartbeat_at - make_interval(secs => :s) "
                        "WHERE job_name = :j AND run_date = :d"), {"s": seconds, "j": job, "d": d})
        db.commit()
    finally:
        db.close()


class Counter:
    def __init__(self, fail_first=0, result=None):
        self.calls = 0
        self.fail_first = fail_first
        self.result = result if result is not None else {"ok": True}
        self.lock = threading.Lock()

    def __call__(self, db, c):
        with self.lock:
            self.calls += 1
            n = self.calls
        if n <= self.fail_first:
            raise ConnectionError(f"boom {n}")      # allow-listed transient type (ADR-008)
        return self.result


# ------------------------------------------------------------------ duplicate-execution protection
def test_concurrent_workers_run_the_job_exactly_once():
    job, fn = _job(), Counter()
    barrier = threading.Barrier(8)

    def worker(i):
        barrier.wait()
        return run_job(job, D0, fn, now=T0, worker=f"w{i}")

    with ThreadPoolExecutor(8) as ex:
        outs = list(ex.map(worker, range(8)))
    assert fn.calls == 1
    assert sorted(o.status for o in outs) == ["SKIPPED"] * 7 + ["SUCCEEDED"]
    st = _row(job)
    assert (st.status, st.attempts) == ("SUCCEEDED", 1)


def test_succeeded_run_is_never_repeated_for_that_date_but_next_date_runs():
    job, fn = _job(), Counter()
    assert run_job(job, D0, fn, now=T0).status == "SUCCEEDED"
    again = run_job(job, D0, fn, now=T0 + timedelta(hours=1))
    assert (again.status, again.reason, fn.calls) == ("SKIPPED", "not_claimed", 1)
    assert run_job(job, D0 + timedelta(days=1), fn, now=T0 + timedelta(days=1)).status == "SUCCEEDED"
    assert fn.calls == 2


def test_result_and_mode_are_recorded_and_default_is_report_only():
    job = _job()
    out = run_job(job, D0, Counter(result={"balanced": True, "accounts": 3}), now=T0)
    assert {k: v for k, v in out.result.items() if k != "duration_ms"} == {"balanced": True, "accounts": 3}
    assert out.result["duration_ms"] >= 0                    # the runner adds the measured duration
    st = _row(job)
    assert st.result == out.result and st.mode == "REPORT_ONLY" and st.error is None
    assert st.finished_at is not None


# ------------------------------------------------------------------ retries
def test_failure_is_recorded_then_retried_after_backoff_and_succeeds():
    job, fn = _job(), Counter(fail_first=1)
    out = run_job(job, D0, fn, now=T0)
    assert out.status == "FAILED" and "boom 1" in out.error
    st = _row(job)
    assert (st.status, st.attempts) == ("FAILED", 1)
    assert st.next_retry_at == T0 + timedelta(seconds=svc.backoff_seconds(1))

    early = run_job(job, D0, fn, now=T0 + timedelta(seconds=5))               # inside the backoff window
    assert early.status == "SKIPPED" and fn.calls == 1

    late = run_job(job, D0, fn, now=st.next_retry_at + timedelta(seconds=1))  # after it
    assert late.status == "SUCCEEDED" and late.attempts == 2 and fn.calls == 2
    done = _row(job)
    assert (done.status, done.attempts, done.error, done.next_retry_at) == ("SUCCEEDED", 2, None, None)


def test_backoff_grows_exponentially_and_is_capped():
    assert [svc.backoff_seconds(n, base=60, cap=3600) for n in (1, 2, 3, 4, 5, 6, 7, 8)] == \
           [60, 120, 240, 480, 960, 1920, 3600, 3600]


def test_retries_stop_at_max_attempts_and_the_row_stays_failed():
    job, fn = _job(), Counter(fail_first=99)
    t = T0
    attempts = []
    for _ in range(6):
        out = run_job(job, D0, fn, now=t, max_attempts=3)
        attempts.append(out.status)
        t += timedelta(hours=2)
    assert attempts == ["FAILED", "FAILED", "FAILED", "SKIPPED", "SKIPPED", "SKIPPED"]
    st = _row(job)
    assert (st.status, st.attempts, st.next_retry_at) == ("FAILED", 3, None)
    assert fn.calls == 3


def test_error_text_is_truncated():
    job = _job()

    def fn(db, c):
        raise ValueError("x" * 10_000)
    run_job(job, D0, fn, now=T0)
    assert len(_row(job).error) <= 2000


# ------------------------------------------------------------------ crash recovery (stale RUNNING)
def test_fresh_running_row_is_not_taken_over_but_a_stale_one_is():
    job = _job()
    db = SessionLocal()
    try:
        c1 = claim(db, job, D0, worker="dead-worker", now=T0)                  # claimed, never finished
        assert c1 and c1.attempts == 1
        assert claim(db, job, D0, worker="w2", now=T0 + timedelta(seconds=60), stale_after=900) is None
        c2 = claim(db, job, D0, worker="w2", now=T0 + timedelta(seconds=901), stale_after=900)
        assert c2 and c2.attempts == 2
        assert _row(job).claimed_by == "w2"
    finally:
        db.close()


def test_taken_over_worker_cannot_overwrite_its_successor():
    job = _job()
    db = SessionLocal()
    try:
        old = claim(db, job, D0, worker="slow", now=T0)
        new = claim(db, job, D0, worker="fast", now=T0 + timedelta(seconds=1000), stale_after=900)
        assert new.attempts == 2
        svc.finish_success(db, new, {"by": "fast"}, now=T0 + timedelta(seconds=1010))
        with pytest.raises(svc.LostClaim):                                     # the slow worker finally finishes
            svc.finish_success(db, old, {"by": "slow"})
        with pytest.raises(svc.LostClaim):
            svc.finish_failure(db, old, "late failure")
        with pytest.raises(svc.LostClaim):
            svc.heartbeat(db, old)
        st = _row(job)
        assert st.status == "SUCCEEDED" and st.result == {"by": "fast"} and st.error is None
    finally:
        db.close()


def test_heartbeat_keeps_a_long_job_from_being_taken_over():
    job = _job()
    db = SessionLocal()
    try:
        c = claim(db, job, D0, worker="w1", now=T0)
        svc.heartbeat(db, c, now=T0 + timedelta(seconds=800))
        assert claim(db, job, D0, worker="w2", now=T0 + timedelta(seconds=1000), stale_after=900) is None
    finally:
        db.close()


def test_job_that_loses_its_claim_reports_skipped_not_an_error():
    job = _job()
    seen = {}

    def slow(db, c):
        _age(job, 5000)                       # another scheduler decides this run is dead ...
        other = SessionLocal()
        try:
            seen["takeover"] = claim(other, job, D0, worker="other", now=T0 + timedelta(seconds=5000),
                                     stale_after=900)
        finally:
            other.close()
        return {"late": True}                 # ... and takes it over while we are still working
    out = run_job(job, D0, slow, now=T0)
    assert seen["takeover"] is not None
    assert (out.status, out.reason) == ("SKIPPED", "lost_claim")
    assert _row(job).status == "RUNNING"      # the successor still owns it


# ------------------------------------------------------------------ job errors never escape
def test_a_failing_job_never_raises_out_of_run_job():
    job = _job()

    def fn(db, c):
        raise KeyError("missing")
    out = run_job(job, D0, fn, now=T0)
    assert out.status == "FAILED" and "KeyError" in out.error


def test_status_is_published_on_system_checks():
    job = _job()
    run_job(job, D0, Counter(), now=T0)
    bad = _job()
    run_job(bad, D0, Counter(fail_first=9), now=T0)
    db = SessionLocal()
    try:
        got = dict(db.execute(text("SELECT check_name, status FROM system_checks WHERE check_name = ANY(:n)"),
                              {"n": [f"scheduler:{job}", f"scheduler:{bad}"]}).all())
    finally:
        db.close()
    assert got == {f"scheduler:{job}": "OK", f"scheduler:{bad}": "FAILED"}


# ------------------------------------------------------------------ schedule evaluation (tick)
def _spec(name, hhmm="23:55", fn=None):
    return JobSpec(name, hhmm, fn or Counter())


def test_due_run_date_waits_for_the_slot_and_is_utc():
    spec = _spec("x", "23:55")
    assert svc.due_run_date(spec, datetime(2030, 1, 15, 23, 54, 59, tzinfo=timezone.utc)) is None
    assert svc.due_run_date(spec, datetime(2030, 1, 15, 23, 55, tzinfo=timezone.utc)) == date(2030, 1, 15)
    # an aware non-UTC time is converted: 2030-01-16 03:30 +05:30 == 2030-01-15 22:00 UTC (before the slot)
    ist = timezone(timedelta(hours=5, minutes=30))
    assert svc.due_run_date(spec, datetime(2030, 1, 16, 3, 30, tzinfo=ist)) is None


def test_schedule_time_can_be_overridden_by_environment_and_is_validated(monkeypatch):
    spec = _spec("my_job", "23:55")
    monkeypatch.setenv("NOVAPAY_SCHEDULE_MY_JOB_AT", "01:30")
    assert svc.scheduled_time(spec) == (1, 30)
    monkeypatch.setenv("NOVAPAY_SCHEDULE_MY_JOB_AT", "25:99")
    with pytest.raises(ValueError):
        svc.scheduled_time(spec)
    with pytest.raises(ValueError):
        svc.parse_hhmm("noon")


def test_tick_runs_only_enabled_due_jobs_once(monkeypatch):
    on, off, early = _job(), _job(), _job()
    fn_on, fn_off, fn_early = Counter(), Counter(), Counter()
    for name, hhmm, fn in ((on, "23:55", fn_on), (off, "23:55", fn_off), (early, "23:59", fn_early)):
        monkeypatch.setitem(svc.REGISTRY, name, JobSpec(name, hhmm, fn))
    first = svc.tick(now=T0, enabled=(on, early))                  # 23:56: `on` is due, `early` (23:59) is not
    assert [(o.job_name, o.status) for o in first] == [(on, "SUCCEEDED")]
    second = svc.tick(now=T0 + timedelta(seconds=30), enabled=(on, early))
    assert [(o.job_name, o.status) for o in second] == [(on, "SKIPPED")]
    assert (fn_on.calls, fn_off.calls, fn_early.calls) == (1, 0, 0)   # `off` was never enabled


def test_tick_ignores_unknown_enabled_job_names():
    assert svc.tick(now=T0, enabled=("no_such_job",)) == []


@pytest.mark.parametrize("name", ["", "Upper", "has space", "1leading", "x" * 41, "semi;colon"])
def test_register_rejects_invalid_job_names(name):
    with pytest.raises(ValueError):
        svc.register(JobSpec(name, "00:00", Counter()))


def test_register_accepts_a_valid_name(monkeypatch):
    monkeypatch.setattr(svc, "REGISTRY", {})
    svc.register(JobSpec("eod_trial_balance", "23:55", Counter()))
    assert "eod_trial_balance" in svc.REGISTRY


def test_nothing_is_enabled_or_registered_by_default():
    from app import config
    assert config.SCHEDULER_ENABLED_JOBS == ()
    assert svc.tick(now=T0) == []


# ------------------------------------------------------------------ table constraints
def test_unique_job_and_date_and_check_constraints():
    job = _job()
    db = SessionLocal()
    try:
        ins = ("INSERT INTO job_runs (job_name, run_date, status{extra}) VALUES (:j, :d, :s{vals})")
        db.execute(text(ins.format(extra="", vals="")), {"j": job, "d": D0, "s": "RUNNING"})
        db.commit()
        for params, extra, vals in [
            ({"j": job, "d": D0, "s": "RUNNING"}, "", ""),                                  # duplicate (job, date)
            ({"j": _job(), "d": D0, "s": "BOGUS"}, "", ""),                                 # bad status
            ({"j": _job(), "d": D0, "s": "RUNNING"}, ", finished_at", ", now()"),           # RUNNING but finished
            ({"j": _job(), "d": D0, "s": "FAILED"}, "", ""),                                # FAILED without finished_at
            ({"j": _job(), "d": D0, "s": "RUNNING"}, ", next_retry_at", ", now()"),         # retry only when FAILED
            ({"j": _job(), "d": D0, "s": "RUNNING"}, ", mode", ", 'WILD'"),                 # bad mode
        ]:
            with pytest.raises(IntegrityError):
                db.execute(text(ins.format(extra=extra, vals=vals)), params)
            db.rollback()
    finally:
        db.close()


# ------------------------------------------------------------------ migration 024
def test_migration_024_is_idempotent_and_rolls_back_on_scratch_schema():
    sql = MIGRATION.read_text(encoding="utf-8")
    db = SessionLocal()
    conn = db.connection()
    try:
        conn.exec_driver_sql("CREATE SCHEMA scratch_p1_s4b")
        conn.exec_driver_sql("SET LOCAL search_path TO scratch_p1_s4b")
        conn.exec_driver_sql(sql)
        conn.exec_driver_sql(sql)                                       # second apply is a no-op
        assert conn.exec_driver_sql("SELECT to_regclass('scratch_p1_s4b.job_runs') IS NOT NULL").scalar()
        conn.exec_driver_sql("INSERT INTO job_runs (job_name, run_date, status) VALUES ('a', '2030-01-01', 'RUNNING')")
        m = re.search(r"^-- Rollback[^:]*:\s*(DROP TABLE IF EXISTS job_runs;)", sql, re.M)
        assert m, "migration 024 must document a DROP TABLE rollback"
        conn.exec_driver_sql(m.group(1))
        assert not conn.exec_driver_sql("SELECT to_regclass('scratch_p1_s4b.job_runs') IS NOT NULL").scalar()
        conn.exec_driver_sql(sql)                                       # re-applies after rollback
    finally:
        db.rollback()
        db.close()
    check = SessionLocal()
    try:
        assert check.execute(text("SELECT count(*) FROM pg_namespace WHERE nspname = 'scratch_p1_s4b'")).scalar_one() == 0
        assert check.execute(text("SELECT to_regclass('public.job_runs') IS NOT NULL")).scalar_one()
    finally:
        check.close()


def test_migration_024_touches_no_ledger_object():
    body = "\n".join(l for l in MIGRATION.read_text(encoding="utf-8").splitlines() if not l.lstrip().startswith("--"))
    assert not re.search(r"\b(ledger_entries|journal_transactions|ledger_chain_state)\b", body, re.I)
    assert not re.search(r"\b(truncate|delete\s+from|disable\s+trigger|insert\s+into)\b", body, re.I)


# ------------------------------------------------------------------ terminal failures and operator retry (Stage 5)
class _Terminal(svc.TerminalJobFailure):
    pass


def test_terminal_failure_schedules_no_retry_and_keeps_full_detail():
    job = _job()

    def fn(db, c):
        raise _Terminal("integrity finding: " + "x" * 50)
    out = run_job(job, D0, fn, now=T0)
    assert (out.status, out.reason) == ("FAILED", "terminal_operator_required")
    st = _row(job)
    assert st.status == "FAILED" and st.next_retry_at is None and "integrity finding" in st.error
    for later in (T0 + timedelta(hours=1), T0 + timedelta(days=30)):
        assert run_job(job, D0, fn, now=later).status == "SKIPPED"
    assert _row(job).attempts == 1


def test_tick_does_not_retry_a_terminal_failure():
    job = _job()
    state = Counter()

    def fn(db, c):
        state(db, c)
        raise _Terminal("finding")
    spec = JobSpec(job, "00:00", fn)
    svc.REGISTRY[job] = spec
    try:
        assert [o.status for o in svc.tick(now=T0, enabled=(job,))] == ["FAILED"]
        for i in range(1, 4):                          # stay on the same UTC date (23:57-23:59); a new date is a new run
            assert [o.status for o in svc.tick(now=T0 + timedelta(minutes=i), enabled=(job,))] == ["SKIPPED"]
        assert state.calls == 1
    finally:
        svc.REGISTRY.pop(job, None)


def test_operator_retry_is_the_only_way_past_a_terminal_failure_and_is_recorded():
    job = _job()
    calls = Counter(fail_first=0)
    seq = {"n": 0}

    def fn(db, c):
        seq["n"] += 1
        if seq["n"] == 1:
            raise _Terminal("finding A")
        return {"fixed": True}
    assert run_job(job, D0, fn, now=T0).status == "FAILED"
    ok = run_job(job, D0, fn, now=T0 + timedelta(minutes=5), operator="carol")
    assert (ok.status, ok.attempts) == ("SUCCEEDED", 2)
    st = _row(job)
    assert st.result["previous_error"].endswith("finding A") and st.claimed_by == "operator:carol"


def test_operator_cannot_override_a_succeeded_or_a_live_run():
    job = _job()
    db = SessionLocal()
    try:
        c = claim(db, job, D0, worker="w1", now=T0)                         # live RUNNING
        assert claim(db, job, D0, now=T0 + timedelta(seconds=10), operator="dave") is None
        svc.finish_success(db, c, {"ok": 1}, now=T0 + timedelta(seconds=20))
        assert claim(db, job, D0, now=T0 + timedelta(hours=1), operator="dave") is None
        assert _row(job).status == "SUCCEEDED" and _row(job).attempts == 1
    finally:
        db.close()


def test_operator_retry_ignores_exhausted_attempts_and_backoff():
    job = _job()
    fn = Counter(fail_first=3)
    t = T0
    for _ in range(3):
        run_job(job, D0, fn, now=t, max_attempts=3)
        t += timedelta(hours=2)
    assert _row(job).status == "FAILED" and _row(job).next_retry_at is None
    assert run_job(job, D0, fn, now=t, max_attempts=3).status == "SKIPPED"      # exhausted
    ok = run_job(job, D0, fn, now=t, max_attempts=3, operator="erin")
    assert (ok.status, ok.attempts) == ("SUCCEEDED", 4)


def test_transient_infrastructure_failure_backs_off():
    job = _job()
    run_job(job, D0, Counter(fail_first=1), now=T0)
    assert _row(job).next_retry_at == T0 + timedelta(seconds=svc.backoff_seconds(1))
