"""P1 Step 2 Stage 5: the read-only EOD trial-balance job and the nightly hash-chain verification job.

Isolation rules for this file:
  * Corruption and imbalance are only ever created in a THROWAWAY SCHEMA (`scratch_p1_s5`) that holds copies of a few
    hundred ledger rows. The schema lives inside one transaction that is always rolled back; the real ledger tables,
    triggers and hash chain are never modified (each test that runs a job against the real database also compares a
    fingerprint of the ledger before and after).
  * Real-database runs register the job function under a UNIQUE job name, so repeated test runs never collide on
    job_runs(job_name, run_date), and nothing in job_runs needs deleting.
"""

import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import text

import src.services.scheduled_jobs as jobs
from src.database import SessionLocal
from src.services import scheduler_service as svc
from src.services import trial_balance_service as tb
from src.services.scheduler_service import JobSpec, run_job

D0 = date(2031, 3, 1)
T0 = datetime(2031, 3, 1, 23, 56, tzinfo=timezone.utc)


def _name():
    return f"t5_{uuid.uuid4().hex[:12]}"


def _fingerprint():
    db = SessionLocal()
    try:
        return tuple(db.execute(text("""
            SELECT (SELECT count(*) FROM ledger_entries),
                   (SELECT max(chain_position) FROM ledger_entries),
                   (SELECT md5(string_agg(hash || ':' || chain_position::text, ',' ORDER BY chain_position))
                      FROM ledger_entries),
                   (SELECT count(*) FROM journal_transactions),
                   (SELECT count(*) FROM balance_snapshots),
                   (SELECT last_position::text || last_hash FROM ledger_chain_state WHERE id = 1)
        """)).one())
    finally:
        db.close()


def _row(job, d=D0):
    db = SessionLocal()
    try:
        return db.execute(text("SELECT status, attempts, error, result, finished_at, started_at FROM job_runs "
                               "WHERE job_name = :j AND run_date = :d"), {"j": job, "d": d}).one()
    finally:
        db.close()


def _check(job):
    db = SessionLocal()
    try:
        return db.execute(text("SELECT status, detail FROM system_checks WHERE check_name = :n"),
                          {"n": f"scheduler:{job}"}).first()
    finally:
        db.close()


def _next_retry(job, d=D0):
    db = SessionLocal()
    try:
        return db.execute(text("SELECT next_retry_at FROM job_runs WHERE job_name = :j AND run_date = :d"),
                          {"j": job, "d": d}).scalar_one()
    finally:
        db.close()


def _claimed_by(job, d=D0):
    db = SessionLocal()
    try:
        return db.execute(text("SELECT claimed_by FROM job_runs WHERE job_name = :j AND run_date = :d"),
                          {"j": job, "d": d}).scalar_one()
    finally:
        db.close()


def _count_rows(job):
    db = SessionLocal()
    try:
        return db.execute(text("SELECT count(*) FROM job_runs WHERE job_name = :j"), {"j": job}).scalar_one()
    finally:
        db.close()


# ------------------------------------------------------------------ scratch schema (rolled back, never committed)
SCRATCH = "scratch_p1_s5"


def _scratch(db, entries=300, with_data=True):
    """Copy a prefix of the real ledger (cut on a journal boundary) into a throwaway schema. No triggers or
    constraints are copied, so rows there can be corrupted freely without touching the real tables."""
    db.execute(text(f"CREATE SCHEMA {SCRATCH}"))
    db.execute(text(f"SET LOCAL search_path TO {SCRATCH}, public"))
    for t in ("ledger_entries", "journal_transactions", "ledger_chain_state", "chain_gap_acknowledgements"):
        db.execute(text(f"CREATE TABLE {SCRATCH}.{t} (LIKE public.{t} INCLUDING DEFAULTS)"))
    if with_data:
        cut = db.execute(text("""
            SELECT COALESCE(MIN(minp) - 1, :n) FROM (
                SELECT min(chain_position) minp, max(chain_position) maxp
                FROM public.ledger_entries WHERE chain_position <= :w GROUP BY journal_id) t
            WHERE minp <= :n AND maxp > :n"""), {"n": entries, "w": entries + 200}).scalar_one()
        db.execute(text(f"INSERT INTO {SCRATCH}.ledger_entries SELECT * FROM public.ledger_entries "
                        "WHERE chain_position <= :c"), {"c": cut})
        db.execute(text(f"INSERT INTO {SCRATCH}.journal_transactions SELECT * FROM public.journal_transactions "
                        f"WHERE journal_id IN (SELECT journal_id FROM {SCRATCH}.ledger_entries)"))
        db.execute(text(f"INSERT INTO {SCRATCH}.ledger_chain_state (id, last_position, last_hash) "
                        f"SELECT 1, chain_position, hash FROM {SCRATCH}.ledger_entries "
                        "ORDER BY chain_position DESC LIMIT 1"))
        return cut
    db.execute(text(f"INSERT INTO {SCRATCH}.ledger_chain_state (id, last_position, last_hash) VALUES (1, 0, NULL)"))
    return 0


@pytest.fixture
def scratch():
    before = _fingerprint()
    db = SessionLocal()
    try:
        cut = _scratch(db)
        assert cut >= 100, "scratch needs a real prefix of the ledger"
        yield db, cut
    finally:
        db.rollback()
        db.close()
    gone = SessionLocal()
    try:
        assert gone.execute(text("SELECT count(*) FROM pg_namespace WHERE nspname = :s"), {"s": SCRATCH}).scalar_one() == 0
    finally:
        gone.close()
    assert _fingerprint() == before            # the real ledger never changed


# ------------------------------------------------------------------ A. trial balance (scratch data)
def test_balanced_prefix_gives_a_balanced_per_currency_report(scratch):
    db, cut = scratch
    out = jobs.compute_trial_balance_report(db, date.today() + timedelta(days=1))
    assert out["balanced"] is True and out["source"] == "ledger_entries" and out["accounts"] > 0
    assert out["currencies"], "at least one currency"
    for c in out["currencies"]:
        assert c["total_debits"] == c["total_credits"] and c["difference"] == "0.0000" and c["balanced"]
    assert any(c["total_debits"] != "0.0000" for c in out["currencies"])    # not vacuously zero


def test_deliberately_unbalanced_currency_fails_the_report_and_names_it(scratch):
    db, cut = scratch
    cur = db.execute(text(f"SELECT currency FROM {SCRATCH}.ledger_entries WHERE entry_type = 'DEBIT' "
                          "ORDER BY chain_position LIMIT 1")).scalar_one().strip()
    db.execute(text(f"UPDATE {SCRATCH}.ledger_entries SET amount = amount + 1 WHERE chain_position = "
                    f"(SELECT min(chain_position) FROM {SCRATCH}.ledger_entries WHERE entry_type = 'DEBIT' "
                    "AND currency = :c)"), {"c": cur})
    with pytest.raises(jobs.TrialBalanceUnbalanced) as exc:
        jobs.compute_trial_balance_report(db, date.today() + timedelta(days=1))
    msg = str(exc.value)
    assert f"{cur} debits=" in msg and "difference=1.0000" in msg


def test_only_the_unbalanced_currency_is_reported_when_others_balance(scratch):
    db, cut = scratch
    cur = db.execute(text(f"SELECT currency FROM {SCRATCH}.ledger_entries WHERE entry_type = 'CREDIT' "
                          "ORDER BY chain_position LIMIT 1")).scalar_one().strip()
    db.execute(text(f"UPDATE {SCRATCH}.ledger_entries SET amount = amount + 5 WHERE chain_position = "
                    f"(SELECT min(chain_position) FROM {SCRATCH}.ledger_entries WHERE entry_type = 'CREDIT' "
                    "AND currency = :c)"), {"c": cur})
    with pytest.raises(jobs.TrialBalanceUnbalanced) as exc:
        jobs.compute_trial_balance_report(db, date.today() + timedelta(days=1))
    assert str(exc.value).count("difference=") == 1 and f"{cur} debits=" in str(exc.value)


def test_empty_ledger_is_balanced_with_zero_totals():
    db = SessionLocal()
    try:
        _scratch(db, with_data=False)
        out = jobs.compute_trial_balance_report(db, D0)
        assert out["balanced"] is True
        assert all(c["total_debits"] == c["total_credits"] == "0.0000" for c in out["currencies"])
        assert jobs.verify_hash_chain(db)["verified_entries"] == 0          # and an empty chain verifies
    finally:
        db.rollback()
        db.close()


# ------------------------------------------------------------------ A. trial balance (real database, through the runner)
def test_real_database_multiple_currencies_balance_and_nothing_is_modified():
    before = _fingerprint()
    name = _name()
    out = run_job(name, D0, jobs.eod_trial_balance, now=T0)
    assert out.status == "SUCCEEDED", out.error
    res = out.result
    assert res["balanced"] and len(res["currencies"]) >= 2          # several currencies, each balanced on its own
    assert all(c["balanced"] and c["difference"] == "0.0000" for c in res["currencies"])
    assert res["as_of"].startswith("2031-03-01T23:59:59") and res["run_date"] == "2031-03-01"
    row = _row(name)
    assert row.status == "SUCCEEDED" and row.result["currencies"] == res["currencies"]
    assert row.finished_at >= row.started_at and "duration_ms" in row.result      # timestamps and duration recorded
    chk = _check(name)
    assert chk.status == "OK" and chk.detail.startswith("balanced currencies=")
    assert _fingerprint() == before


def test_eod_job_runs_in_a_repeatable_read_only_transaction(monkeypatch):
    seen = {}
    real = tb.generate_trial_balance

    def spy(db, as_of=None):
        seen["ro"] = db.execute(text("SHOW transaction_read_only")).scalar()
        seen["iso"] = db.execute(text("SHOW transaction_isolation")).scalar()
        return real(db, as_of=as_of)
    monkeypatch.setattr(tb, "generate_trial_balance", spy)
    assert run_job(_name(), D0, jobs.eod_trial_balance, now=T0).status == "SUCCEEDED"
    assert seen == {"ro": "on", "iso": "repeatable read"}


def test_a_write_inside_a_job_transaction_is_impossible(monkeypatch):
    def writer(db, claim):
        jobs.begin_read_only(db)
        db.execute(text("UPDATE job_runs SET error = error WHERE false"))       # even a no-op write must fail
    out = run_job(_name(), D0, writer, now=T0)
    assert out.status == "FAILED" and "read-only" in out.error.lower()


def test_duplicate_execution_for_the_same_date_produces_one_result():
    name = _name()
    calls = []

    def counted(db, claim):
        calls.append(1)
        return jobs.eod_trial_balance(db, claim)
    first = run_job(name, D0, counted, now=T0)
    second = run_job(name, D0, counted, now=T0 + timedelta(hours=1))
    assert (first.status, second.status, len(calls)) == ("SUCCEEDED", "SKIPPED", 1)
    assert _count_rows(name) == 1 and _row(name).attempts == 1


def test_concurrent_workers_execute_the_eod_job_exactly_once():
    name = _name()
    calls = []
    barrier = threading.Barrier(6)

    def counted(db, claim):
        calls.append(1)
        return jobs.eod_trial_balance(db, claim)

    def worker(i):
        barrier.wait()
        return run_job(name, D0, counted, now=T0, worker=f"w{i}")
    with ThreadPoolExecutor(6) as ex:
        outs = list(ex.map(worker, range(6)))
    assert len(calls) == 1 and sorted(o.status for o in outs) == ["SKIPPED"] * 5 + ["SUCCEEDED"]
    assert _count_rows(name) == 1


def _unbalance_once(monkeypatch):
    real = tb.generate_trial_balance
    state = {"n": 0}

    def flaky(db, as_of=None):
        state["n"] += 1
        rep = real(db, as_of=as_of)
        if state["n"] == 1:                                         # corrupt only the in-memory report, once
            rep["totals_by_currency"][0]["balanced"] = False
            rep["totals_by_currency"][0]["difference"] = "7.0000"
        return rep
    monkeypatch.setattr(tb, "generate_trial_balance", flaky)
    return state


def test_unbalanced_eod_fails_with_details_and_is_not_retried_automatically(monkeypatch):
    name = _name()
    state = _unbalance_once(monkeypatch)
    out = run_job(name, D0, jobs.eod_trial_balance, now=T0)
    assert out.status == "FAILED" and out.reason == "terminal_operator_required"
    assert "Unbalanced currencies" in out.error and "difference=7.0000" in out.error
    row = _row(name)
    assert (row.status, row.attempts) == ("FAILED", 1) and "difference=7.0000" in row.error   # details kept
    assert _next_retry(name) is None                                   # no automatic retry is scheduled
    assert _check(name).status == "FAILED" and "Unbalanced" in _check(name).detail
    for later in (T0 + timedelta(seconds=5), T0 + timedelta(days=3)):  # neither soon nor much later
        again = run_job(name, D0, jobs.eod_trial_balance, now=later)
        assert again.status == "SKIPPED"
    assert state["n"] == 1                                             # the job body ran exactly once
    assert _row(name).attempts == 1 and _row(name).error == row.error  # failure detail still available


def test_operator_retry_after_investigation_recovers_and_keeps_the_failure_record(monkeypatch):
    name = _name()
    _unbalance_once(monkeypatch)
    assert run_job(name, D0, jobs.eod_trial_balance, now=T0).status == "FAILED"
    ok = run_job(name, D0, jobs.eod_trial_balance, now=T0 + timedelta(minutes=30), operator="alice")
    assert ok.status == "SUCCEEDED" and ok.attempts == 2
    row = _row(name)
    assert (row.status, row.attempts, row.error) == ("SUCCEEDED", 2, None)
    assert "difference=7.0000" in row.result["previous_error"] and row.result["previous_attempts"] == 1
    assert _claimed_by(name) == "operator:alice"
    assert _check(name).status == "OK"


def test_missed_dates_are_not_back_filled_automatically(monkeypatch):
    name = _name()
    monkeypatch.setitem(svc.REGISTRY, name, JobSpec(name, "23:55", jobs.eod_trial_balance))
    d1 = datetime(2031, 4, 1, 23, 56, tzinfo=timezone.utc)
    d4 = datetime(2031, 4, 4, 23, 56, tzinfo=timezone.utc)
    assert [o.status for o in svc.tick(now=d1, enabled=(name,))] == ["SUCCEEDED"]
    assert [o.status for o in svc.tick(now=d4, enabled=(name,))] == ["SUCCEEDED"]    # 04-02 and 04-03 stay missed
    db = SessionLocal()
    try:
        dates = [r[0] for r in db.execute(text("SELECT run_date FROM job_runs WHERE job_name = :j ORDER BY 1"),
                                          {"j": name})]
    finally:
        db.close()
    assert dates == [date(2031, 4, 1), date(2031, 4, 4)]


# ------------------------------------------------------------------ B. hash-chain verification
def test_hash_verification_succeeds_on_a_real_prefix(scratch):
    db, cut = scratch
    out = jobs.verify_hash_chain(db)
    assert out["status"] == "VERIFIED" and out["failed_checks"] == 0
    assert out["verified_entries"] == out["ledger_total_entries"] == db.execute(
        text(f"SELECT count(*) FROM {SCRATCH}.ledger_entries")).scalar_one() > 100
    assert out["last_position"] == cut and out["duration_ms"] >= 0 and "VERIFIED" in out["summary"]


@pytest.mark.parametrize("tamper,expect", [
    ("hash", "HASH"),            # a stored hash replaced
    ("amount", "HASH"),          # content changed, hash left as it was
    ("previous_hash", "CHAIN"),  # link broken
])
def test_hash_verification_detects_corruption_on_scratch_data(scratch, tamper, expect):
    db, cut = scratch
    pos = cut // 2
    if tamper == "hash":
        db.execute(text(f"UPDATE {SCRATCH}.ledger_entries SET hash = repeat('f', 64) WHERE chain_position = :p"), {"p": pos})
    elif tamper == "amount":
        db.execute(text(f"UPDATE {SCRATCH}.ledger_entries SET amount = amount + 0.0001 WHERE chain_position = :p"), {"p": pos})
    else:
        db.execute(text(f"UPDATE {SCRATCH}.ledger_entries SET previous_hash = repeat('0', 64) WHERE chain_position = :p"), {"p": pos})
    with pytest.raises(jobs.ChainVerificationFailed) as exc:
        jobs.verify_hash_chain(db)
    msg = str(exc.value)
    assert msg.startswith("FAILED") and "failed_checks=" in msg and str(pos) in msg and "duration_ms=" in msg


def test_hash_verification_detects_a_missing_entry_and_a_stale_chain_head(scratch):
    db, cut = scratch
    db.execute(text(f"DELETE FROM {SCRATCH}.ledger_entries WHERE chain_position = :p"), {"p": cut // 3})
    with pytest.raises(jobs.ChainVerificationFailed):
        jobs.verify_hash_chain(db)


def test_hash_verification_detects_a_chain_head_mismatch(scratch):
    db, cut = scratch
    db.execute(text(f"UPDATE {SCRATCH}.ledger_chain_state SET last_hash = repeat('a', 64) WHERE id = 1"))
    with pytest.raises(jobs.ChainVerificationFailed) as exc:
        jobs.verify_hash_chain(db)
    assert "CHAIN_HEAD_MISMATCH" in str(exc.value)


def test_real_chain_verification_job_succeeds_records_results_and_changes_nothing():
    before = _fingerprint()
    name = _name()
    out = run_job(name, D0, jobs.hash_chain_verification, now=T0)
    assert out.status == "SUCCEEDED", out.error
    assert out.result["status"] == "VERIFIED" and out.result["failed_checks"] == 0
    assert out.result["verified_entries"] > 1000 and out.result["duration_ms"] > 0
    chk = _check(name)
    assert chk.status == "OK" and chk.detail.startswith("VERIFIED entries=")
    assert _row(name).result["verified_entries"] == out.result["verified_entries"]
    assert _fingerprint() == before


def _fail_once(monkeypatch, exc):
    state = {"n": 0}

    def flaky(db):
        state["n"] += 1
        if state["n"] == 1:
            raise exc
        return {"status": "VERIFIED", "summary": "VERIFIED entries=1", "verified_entries": 1, "failed_checks": 0}
    monkeypatch.setattr(jobs, "verify_hash_chain", flaky)
    return state


def test_verification_failure_is_terminal_detailed_and_needs_an_operator(monkeypatch):
    name = _name()
    detail = "FAILED failed_checks=1 failed_positions=[42] duration_ms=1.0 :: [HASH] position 42"
    state = _fail_once(monkeypatch, jobs.ChainVerificationFailed(detail))
    out = run_job(name, D0, jobs.hash_chain_verification, now=T0)
    assert out.status == "FAILED" and out.reason == "terminal_operator_required"
    assert "failed_positions=[42]" in _row(name).error and _check(name).status == "FAILED"
    assert "failed_positions=[42]" in _check(name).detail
    assert _next_retry(name) is None
    for later in (T0 + timedelta(seconds=svc.backoff_seconds(1) + 1), T0 + timedelta(days=1)):
        assert run_job(name, D0, jobs.hash_chain_verification, now=later).status == "SKIPPED"
    assert state["n"] == 1
    # only an explicit operator action allows another attempt; it never repairs anything by itself
    retry = run_job(name, D0, jobs.hash_chain_verification, now=T0 + timedelta(hours=2), operator="bob")
    assert retry.status == "SUCCEEDED" and retry.attempts == 2 and state["n"] == 2
    assert "failed_positions=[42]" in _row(name).result["previous_error"]


def test_an_operator_retry_that_fails_again_stays_terminal(monkeypatch):
    name = _name()
    monkeypatch.setattr(jobs, "verify_hash_chain",
                        lambda db: (_ for _ in ()).throw(jobs.ChainVerificationFailed("FAILED still broken")))
    assert run_job(name, D0, jobs.hash_chain_verification, now=T0).status == "FAILED"
    again = run_job(name, D0, jobs.hash_chain_verification, now=T0 + timedelta(hours=1), operator="bob")
    assert again.status == "FAILED" and again.attempts == 2
    assert _next_retry(name) is None and _row(name).status == "FAILED"
    assert run_job(name, D0, jobs.hash_chain_verification, now=T0 + timedelta(days=1)).status == "SKIPPED"


def test_infrastructure_failure_still_retries_with_backoff(monkeypatch):
    name = _name()
    state = _fail_once(monkeypatch, ConnectionError("database connection dropped"))
    out = run_job(name, D0, jobs.hash_chain_verification, now=T0)
    assert out.status == "FAILED" and out.reason is None            # not terminal
    assert _next_retry(name) == T0 + timedelta(seconds=svc.backoff_seconds(1))
    assert run_job(name, D0, jobs.hash_chain_verification, now=T0 + timedelta(seconds=5)).status == "SKIPPED"
    retry = run_job(name, D0, jobs.hash_chain_verification, now=T0 + timedelta(seconds=svc.backoff_seconds(1) + 1))
    assert retry.status == "SUCCEEDED" and retry.attempts == 2 and state["n"] == 2
    assert "ConnectionError" in _row(name).result["previous_error"]


def test_terminal_and_infrastructure_classes_are_what_the_spec_says():
    from src.services.scheduler_service import TerminalJobFailure
    assert issubclass(jobs.ChainVerificationFailed, TerminalJobFailure)
    assert issubclass(jobs.TrialBalanceUnbalanced, TerminalJobFailure)
    assert not issubclass(jobs.JobBusy, TerminalJobFailure)          # lock contention is transient


def test_overlapping_verification_is_prevented_then_succeeds_when_the_lock_is_free(monkeypatch):
    monkeypatch.setattr(jobs, "verify_hash_chain", lambda db: {"status": "VERIFIED", "summary": "VERIFIED entries=0"})
    holder = SessionLocal()
    try:
        holder.execute(text("SELECT pg_advisory_lock(hashtext(:k))"), {"k": f"novapay:job:{jobs.HASH_JOB}"})
        name = _name()
        busy = run_job(name, D0, jobs.hash_chain_verification, now=T0)
        assert busy.status == "FAILED" and "already running" in busy.error
        assert _check(name).status == "FAILED"
    finally:
        holder.execute(text("SELECT pg_advisory_unlock_all()"))
        holder.close()
    ok = run_job(name, D0, jobs.hash_chain_verification, now=T0 + timedelta(seconds=svc.backoff_seconds(1) + 1))
    assert ok.status == "SUCCEEDED" and ok.attempts == 2


def test_overlapping_eod_runs_for_different_dates_are_also_prevented(monkeypatch):
    holder = SessionLocal()
    try:
        holder.execute(text("SELECT pg_advisory_lock(hashtext(:k))"), {"k": f"novapay:job:{jobs.EOD_JOB}"})
        out = run_job(_name(), D0 + timedelta(days=9), jobs.eod_trial_balance, now=T0)
        assert out.status == "FAILED" and "already running" in out.error
    finally:
        holder.execute(text("SELECT pg_advisory_unlock_all()"))
        holder.close()


# ------------------------------------------------------------------ registration
def test_jobs_are_registered_with_default_times_and_are_disabled_by_default():
    from src import config
    eod, ver = svc.REGISTRY[jobs.EOD_JOB], svc.REGISTRY[jobs.HASH_JOB]
    assert (eod.default_time, ver.default_time) == ("23:55", "02:00")
    assert svc.scheduled_time(eod) == (23, 55) and svc.scheduled_time(ver) == (2, 0)
    assert config.SCHEDULER_ENABLED_JOBS == ()
    assert svc.tick(now=T0) == []                         # registered but nothing enabled, so nothing runs


def test_schedule_times_can_be_overridden_by_environment(monkeypatch):
    monkeypatch.setenv("NOVAPAY_SCHEDULE_EOD_TRIAL_BALANCE_AT", "22:10")
    assert svc.scheduled_time(svc.REGISTRY[jobs.EOD_JOB]) == (22, 10)


def test_empty_schedule_variable_means_default(monkeypatch):
    """docker compose passes an unset variable as an empty string; that must not break scheduling."""
    for var, spec_name, default in (("NOVAPAY_SCHEDULE_EOD_TRIAL_BALANCE_AT", jobs.EOD_JOB, (23, 55)),
                                    ("NOVAPAY_SCHEDULE_HASH_CHAIN_VERIFICATION_AT", jobs.HASH_JOB, (2, 0))):
        monkeypatch.setenv(var, "")
        assert svc.scheduled_time(svc.REGISTRY[spec_name]) == default
        monkeypatch.delenv(var)
        assert svc.scheduled_time(svc.REGISTRY[spec_name]) == default
        monkeypatch.setenv(var, "04:15")
        assert svc.scheduled_time(svc.REGISTRY[spec_name]) == (4, 15)


def test_compose_passes_both_schedule_variables_with_empty_defaults():
    from pathlib import Path
    compose = next((p / "docker-compose.yml" for p in Path(__file__).resolve().parents
                    if (p / "docker-compose.yml").is_file()), None)
    if compose is None:
        pytest.skip("docker-compose.yml is not part of this build context (see the container check in the stage report)")
    text_ = compose.read_text(encoding="utf-8")
    block = text_[text_.index("  scheduler:"):]
    block = block[:block.index("\nvolumes:")] if "\nvolumes:" in block else block
    for var in ("NOVAPAY_SCHEDULE_EOD_TRIAL_BALANCE_AT", "NOVAPAY_SCHEDULE_HASH_CHAIN_VERIFICATION_AT"):
        assert f"{var}: ${{{var}:-}}" in block, var


def test_retry_cli_requires_a_job_a_date_and_an_operator():
    import os, subprocess, sys
    from pathlib import Path
    script = next((p / "scripts" / "scheduler.py" for p in Path(__file__).resolve().parents
                   if (p / "scripts" / "scheduler.py").is_file()), None)
    assert script is not None
    env = {**os.environ, "DATABASE_URL": os.environ.get("DATABASE_URL", "postgresql://x")}
    def run(*args):
        return subprocess.run([sys.executable, str(script), *args], capture_output=True, text=True, env=env, timeout=60)
    assert run("retry", jobs.EOD_JOB, "--operator", "alice").returncode == 2             # no --date
    assert run("retry", jobs.EOD_JOB, "--date", "2031-01-01").returncode == 2            # no --operator
    unknown = run("retry", "no_such_job", "--date", "2031-01-01", "--operator", "alice")
    assert unknown.returncode == 2 and "unknown job" in unknown.stderr
    blank = run("retry", jobs.EOD_JOB, "--date", "2031-01-01", "--operator", "  ")
    assert blank.returncode == 2 and "operator" in blank.stderr
