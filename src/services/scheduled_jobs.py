"""Scheduled operational jobs (ADR-008 Decision 3). Both jobs here are strictly READ-ONLY.

  eod_trial_balance        23:55 UTC  per-currency trial balance from the ledger; FAILS if any currency is unbalanced
  hash_chain_verification  02:00 UTC  full hash-chain verification (same engine as scripts/verify_hashes.py)
  fx_revaluation_report    23:30 UTC  REPORT-ONLY foreign-currency exposure and unrealised-FX figures; posts nothing

Each job runs inside one `READ ONLY` transaction (so an accidental write raises instead of persisting) and takes a
transaction-scoped advisory lock so two executions can never overlap, even for different run dates. Neither job
repairs, rewrites or posts anything: a failure is reported (job_runs.error, system_checks) for a human to act on.
The pure functions (`compute_trial_balance_report`, `verify_hash_chain`) take any session, so tests can run them
against an isolated scratch schema.
"""

import time
from datetime import date, datetime, time as dtime, timezone

from sqlalchemy import text

from src.services import scheduler_service as svc
from src.services.audit_service import verify_chain
from src.services.scheduler_service import JobBusy, JobSpec, TerminalJobFailure  # noqa: F401 (JobBusy re-exported)
from src.services import trial_balance_service as tb
from src.services.fx_revaluation_report import compute_fx_report

EOD_JOB = "eod_trial_balance"
HASH_JOB = "hash_chain_verification"
FX_JOB = "fx_revaluation_report"
FX_POST_JOB = "fx_revaluation_posting"
FX_MONITOR_JOB = "fx_holding_monitor"


class TrialBalanceUnbalanced(TerminalJobFailure):
    """An unbalanced currency is a finding for a human, not a transient error: no automatic retry."""


class ChainVerificationFailed(TerminalJobFailure):
    """A hash-chain finding is never retried automatically and never repaired by this code."""


def begin_read_only(db) -> None:
    """Must be the first statement of the job's transaction: consistent snapshot, writes impossible."""
    db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))


def lock_or_busy(db, job_name: str) -> None:
    got = db.execute(text("SELECT pg_try_advisory_xact_lock(hashtext(:k))"),
                     {"k": f"novapay:job:{job_name}"}).scalar_one()
    if not got:
        raise JobBusy(f"{job_name} is already running (advisory lock held); will retry")


def end_of_day(run_date: date) -> datetime:
    return datetime.combine(run_date, dtime.max, tzinfo=timezone.utc)


# ----------------------------------------------------------------------------- end-of-day trial balance
def compute_trial_balance_report(db, run_date: date) -> dict:
    """Trial balance as of the end of `run_date` (UTC), from the ledger itself, per currency. Raises if unbalanced."""
    started = time.perf_counter()
    report = tb.generate_trial_balance(db, as_of=end_of_day(run_date))
    currencies = report["totals_by_currency"]
    bad = [c for c in currencies if not c["balanced"]]
    if bad:
        raise TrialBalanceUnbalanced(
            "Unbalanced currencies: " + "; ".join(
                f"{c['currency']} debits={c['total_debits']} credits={c['total_credits']} difference={c['difference']}"
                for c in bad))
    return {
        "job": EOD_JOB,
        "run_date": run_date.isoformat(),
        "as_of": report["as_of_date"],
        "source": report["source"],
        "balanced": True,
        "currencies": currencies,
        "accounts": len(report["accounts"]),
        "duration_ms": round((time.perf_counter() - started) * 1000, 2),
        "summary": "balanced currencies=" + (",".join(c["currency"] for c in currencies) or "none"),
    }


def eod_trial_balance(db, claim) -> dict:
    begin_read_only(db)
    lock_or_busy(db, EOD_JOB)
    try:
        return compute_trial_balance_report(db, claim.run_date)
    except TrialBalanceUnbalanced as exc:
        _alert_unbalanced(claim.run_date, str(exc))        # Part C case study 1: minutes, not days - page operations now
        raise


def _alert_unbalanced(run_date, message: str) -> None:
    """Own session (the job transaction is READ ONLY). Never raises: the finding itself must still fail the job."""
    try:
        from src.database import SessionLocal
        from src.services import ops_service
        s = SessionLocal()
        try:
            ops_service.raise_alert(s, "CRITICAL", "TRIAL_BALANCE", f"End-of-day trial balance is unbalanced for {run_date}: {message}",
                                    {"run_date": run_date.isoformat()}, dedupe_key=f"trial-balance-{run_date.isoformat()}")
        finally:
            s.close()
    except Exception:                                # noqa: BLE001
        svc._log("eod_alert_failed", job=EOD_JOB)


# ----------------------------------------------------------------------------- nightly hash-chain verification
def verify_hash_chain(db) -> dict:
    """Run the existing verifier; raise with the first findings when the chain does not verify."""
    started = time.perf_counter()
    result = verify_chain(db)
    duration = round((time.perf_counter() - started) * 1000, 2)
    if result["status"] != "VERIFIED":
        first = "; ".join(f"[{e['type']}] position {e.get('chain_position', '-')}: {e['message']}"
                          for e in result["errors"][:5])
        raise ChainVerificationFailed(
            f"FAILED failed_checks={result['failed_checks']} "
            f"failed_positions={result['failed_positions'][:10]} duration_ms={duration} :: {first}")
    return {
        "job": HASH_JOB,
        "status": "VERIFIED",
        "ledger_total_entries": result["ledger_total_entries"],
        "verified_entries": result["verified_entries"],
        "failed_checks": result["failed_checks"],
        "last_position": result["last_position"],
        "duration_ms": duration,
        "summary": f"VERIFIED entries={result['verified_entries']} last_position={result['last_position']} "
                   f"duration_ms={duration}",
    }


def hash_chain_verification(db, claim) -> dict:
    begin_read_only(db)
    lock_or_busy(db, HASH_JOB)
    try:
        return verify_hash_chain(db)
    except ChainVerificationFailed:
        _quarantine_after_failure()        # spec A10.5: quarantine the failing entries and alert operations; the job still fails
        raise


def _quarantine_after_failure() -> None:
    """Runs in its own session (the job's transaction is READ ONLY). Never raises: the verification failure is what matters."""
    try:
        from src.database import SessionLocal
        from src.services import quarantine_service
        s = SessionLocal()
        try:
            quarantine_service.scan_and_quarantine(s, "SYSTEM:scheduler")
        finally:
            s.close()
    except Exception:                                # noqa: BLE001
        svc._log("quarantine_after_failure_failed", job=HASH_JOB)


# ----------------------------------------------------------------------------- FX report (REPORT ONLY, never posts)
def fx_revaluation_report(db, claim) -> dict:
    """Exposure, rate health and the unrealised result revaluation WOULD book. Reads only; the READ ONLY transaction
    makes any write raise. An incomplete valuation (missing/stale rate) is reported, not retried: it succeeds with
    `complete=false`, `check_status=WARNING` and a warning log, because only new rates can fix it, not a retry."""
    begin_read_only(db)
    lock_or_busy(db, FX_JOB)
    report = compute_fx_report(db, svc.utcnow(), claim.run_date)
    if not report["complete"]:
        svc._log("fx_report_incomplete", run_date=claim.run_date, unvalued=[u["currency"] for u in report["unvalued"]],
                 rate_issues=report["rate_issues"], errors=report["errors"])
    return report


def fx_revaluation_posting(db, claim) -> dict:
    """Nightly unrealised FX revaluation POSTING (spec A3.3: "a revaluation batch job that runs nightly and produces journal
    entries for unrealised FX movements"). LIVE mode: it posts the revaluation journal (type 23) through the normal pipeline with
    the key `fxreval-<run date>`, so it is exactly-once per date; NOTHING_TO_REVALUE is a normal outcome. It refuses a stale or
    missing rate instead of inventing one (the revaluation plan raises), which fails the run for an operator."""
    from src.errors import ApiError
    from src.services.transaction_executor import process_transaction
    try:
        res = process_transaction("SYSTEM:scheduler", f"fxreval-{claim.run_date.isoformat()}", {
            "transaction_type": "FX_REVALUATION", "payload": {"as_of_date": claim.run_date.isoformat()}})
    except ApiError as exc:
        if exc.error_type == "NOTHING_TO_REVALUE":
            return {"job": FX_POST_JOB, "posted": False, "summary": "nothing to revalue (unrealised result already up to date)"}
        if exc.error_type == "ALREADY_REVALUED":
            return {"job": FX_POST_JOB, "posted": False, "summary": "already revalued for this date"}
        raise
    return {"job": FX_POST_JOB, "posted": True, "journal_id": res.body["journal_id"],
            "summary": f"posted revaluation journal {res.body['journal_id']}"}


def fx_holding_monitor(db, claim) -> dict:
    """Part C case study 2: liability drift (exact) and rounding residue, with alerts. Reads only; alerts use their own session."""
    from src.database import SessionLocal
    from src.services import fx_monitor
    begin_read_only(db)
    lock_or_busy(db, FX_MONITOR_JOB)
    result = fx_monitor.check(db, claim.run_date, raise_alerts=False)
    if result["findings"]:
        s = SessionLocal()
        try:
            fx_monitor.check(s, claim.run_date, raise_alerts=True)
        finally:
            s.close()
    return {"job": FX_MONITOR_JOB, "status": result["status"], "findings": len(result["findings"]),
            "summary": f"{result['status']} findings={len(result['findings'])}"}


svc.register(JobSpec(EOD_JOB, "23:55", eod_trial_balance))
svc.register(JobSpec(FX_MONITOR_JOB, "23:40", fx_holding_monitor))
svc.register(JobSpec(HASH_JOB, "02:00", hash_chain_verification))
svc.register(JobSpec(FX_JOB, "23:30", fx_revaluation_report))
svc.register(JobSpec(FX_POST_JOB, "23:45", fx_revaluation_posting, mode="LIVE"))
