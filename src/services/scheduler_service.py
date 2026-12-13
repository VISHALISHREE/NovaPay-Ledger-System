"""Duplicate-safe, retrying job runner (ADR-008 Decision 3).

A job run is identified by (job_name, run_date) where run_date is the UTC date of the scheduled slot. A worker must
CLAIM the run before executing it:

  * it inserts the row (ON CONFLICT DO NOTHING) and wins, or
  * it finds an existing row and, under a row lock, takes it over only if it is FAILED with retries left and its
    backoff elapsed, or RUNNING with a stale heartbeat (presumed dead).

SUCCEEDED rows are never re-run. Completion is guarded by the attempt number, so a worker that was taken over cannot
overwrite its successor's result. The job itself runs in its OWN session; this module only writes job_runs and
system_checks. Nothing here posts to the ledger; a job that posts must do so through the normal transaction path.
"""

import json
import logging
import os
import re
import socket
import time
import traceback
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Callable

from sqlalchemy import text
from sqlalchemy.exc import InterfaceError, OperationalError

from src import config
from src.database import SessionLocal

logger = logging.getLogger("novapay.scheduler")

REPORT_ONLY = "REPORT_ONLY"
LIVE = "LIVE"
_ERROR_MAX = 2000


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def worker_id() -> str:
    return f"{socket.gethostname()}:{os.getpid()}"[:100]


def _log(event: str, **fields) -> None:
    logger.info(json.dumps({"event": event, **fields}, default=str))


@dataclass(frozen=True)
class Claim:
    id: int
    job_name: str
    run_date: date
    attempts: int
    mode: str


@dataclass(frozen=True)
class Outcome:
    status: str                      # SUCCEEDED | FAILED | SKIPPED
    job_name: str
    run_date: date
    attempts: int | None = None
    result: dict | None = None
    error: str | None = None
    reason: str | None = None


def backoff_seconds(attempts: int, base: int | None = None, cap: int | None = None) -> int:
    base = config.SCHEDULER_BACKOFF_BASE_SECONDS if base is None else base
    cap = config.SCHEDULER_BACKOFF_CAP_SECONDS if cap is None else cap
    return min(base * (2 ** max(attempts - 1, 0)), cap)


def claim(db, job_name: str, run_date: date, *, mode: str = REPORT_ONLY, worker: str | None = None,
          max_attempts: int | None = None, stale_after: int | None = None,
          now: datetime | None = None, operator: str | None = None,
          reason_text: str | None = None) -> Claim | None:
    """Return a Claim if this worker may run the job now, else None. Commits its own bookkeeping.

    A FAILED run with no next_retry_at (a terminal failure, or retries exhausted) is never retried automatically;
    only an explicit `operator` claim may take it over. An operator can never override a SUCCEEDED run or a RUNNING run
    with a fresh heartbeat. An operator claim writes its audit row (job_run_events) in the SAME transaction as the
    takeover; `reason_text` is optional (blank = NULL).
    """
    now = now or utcnow()
    operator, reason_text = clean_operator_input(operator, reason_text)
    worker = worker or worker_id()
    max_attempts = config.SCHEDULER_MAX_ATTEMPTS if max_attempts is None else max_attempts
    stale_after = config.SCHEDULER_STALE_AFTER_SECONDS if stale_after is None else stale_after

    won = db.execute(text("""
        INSERT INTO job_runs (job_name, run_date, status, mode, attempts, claimed_by, started_at, heartbeat_at)
        VALUES (:j, :d, 'RUNNING', :m, 1, :w, :now, :now)
        ON CONFLICT (job_name, run_date) DO NOTHING
        RETURNING id"""), {"j": job_name, "d": run_date, "m": mode, "w": worker, "now": now}).first()
    if won:
        db.commit()
        _log("job_claimed", job=job_name, run_date=run_date, attempts=1, takeover=False)
        return Claim(won[0], job_name, run_date, 1, mode)

    row = db.execute(text("""
        SELECT id, status, attempts, heartbeat_at, next_retry_at, error
        FROM job_runs WHERE job_name = :j AND run_date = :d FOR UPDATE"""),
        {"j": job_name, "d": run_date}).one()
    rid, status, attempts, heartbeat, next_retry, prev_error = row

    reason = None
    if status == "SUCCEEDED":
        reason = "already_succeeded"
    elif status == "RUNNING" and heartbeat > now - timedelta(seconds=stale_after):
        reason = "running_elsewhere"
    elif operator and status == "FAILED":
        reason = None                                   # explicit operator retry after investigation
    elif attempts >= max_attempts:
        reason = "attempts_exhausted"
    elif status == "FAILED" and next_retry is None:
        reason = "operator_required"                    # terminal failure: no automatic retry
    elif status == "FAILED" and next_retry > now:
        reason = "backoff"
    if reason:
        db.rollback()
        _log("job_skipped", job=job_name, run_date=run_date, reason=reason, attempts=attempts)
        return None

    takeover = status == "RUNNING"
    db.execute(text("""
        UPDATE job_runs SET status = 'RUNNING', attempts = attempts + 1, claimed_by = :w, mode = :m,
               started_at = :now, heartbeat_at = :now, finished_at = NULL, next_retry_at = NULL
        WHERE id = :id"""), {"w": worker, "m": mode, "now": now, "id": rid})
    if operator:                                        # audit row commits atomically with the takeover
        db.execute(text("""
            INSERT INTO job_run_events (job_name, run_date, attempt, event_type, operator, reason,
                                        previous_status, previous_attempts, previous_error, created_at)
            VALUES (:j, :d, :a, 'OPERATOR_RETRY', :o, :r, :ps, :pa, :pe, :now)"""),
            {"j": job_name, "d": run_date, "a": attempts + 1, "o": operator, "r": reason_text, "ps": status,
             "pa": attempts, "pe": prev_error, "now": now})
        _log("job_operator_retry", job=job_name, run_date=run_date, attempt=attempts + 1, operator=operator,
             reason=reason_text, previous_status=status, previous_attempts=attempts)
    db.commit()
    _log("job_claimed", job=job_name, run_date=run_date, attempts=attempts + 1, takeover=takeover)
    return Claim(rid, job_name, run_date, attempts + 1, mode)


class TerminalJobFailure(Exception):
    """A failure that retrying cannot fix (an integrity or validation finding, not an infrastructure problem).

    The run is marked FAILED with its full detail, NO automatic retry is scheduled, and the next attempt needs an
    explicit operator action (`scripts/scheduler.py retry`).
    """


class JobBusy(Exception):
    """Another execution of this job holds the advisory lock; this attempt is retried later (transient)."""


# Explicit allow-list (ADR-008): ONLY these exceptions are retried automatically, with exponential backoff.
# Everything else, including every unexpected exception (ValueError, TypeError, ...), is terminal.
TRANSIENT_EXCEPTIONS: tuple[type[BaseException], ...] = (
    OperationalError, InterfaceError, ConnectionError, TimeoutError, JobBusy)


def is_terminal(exc: BaseException) -> bool:
    """True when the run must NOT be retried automatically (operator action required).

    A TerminalJobFailure is terminal unconditionally, even if it also derives from a transient type: the explicit
    terminal check comes first, so widening TRANSIENT_EXCEPTIONS can never make an integrity finding retryable.
    """
    if isinstance(exc, TerminalJobFailure):
        return True
    return not isinstance(exc, TRANSIENT_EXCEPTIONS)


REASON_MAX = 1000


def clean_operator_input(operator: str | None, reason: str | None) -> tuple[str | None, str | None]:
    """Normalise operator/reason. A blank operator is an error when given; a blank reason becomes None."""
    if operator is not None:
        operator = operator.strip()
        if not operator:
            raise ValueError("operator must name the person taking responsibility")
        if len(operator) > 100 - len("operator:"):
            raise ValueError("operator name is too long (max 91 characters)")
    if reason is not None:
        reason = reason.strip() or None
        if reason is not None and len(reason) > REASON_MAX:
            raise ValueError(f"reason is too long ({len(reason)} > {REASON_MAX} characters)")
    return operator, reason


def operator_events(db, job_name: str, run_date: date | None = None) -> list[dict]:
    """The audit trail of operator retries, oldest first."""
    rows = db.execute(text("""
        SELECT job_name, run_date, attempt, event_type, operator, reason, previous_status, previous_attempts,
               previous_error, created_at
        FROM job_run_events WHERE job_name = :j AND (CAST(:d AS date) IS NULL OR run_date = :d)
        ORDER BY id"""), {"j": job_name, "d": run_date}).mappings().all()
    return [dict(r) for r in rows]


class LostClaim(Exception):
    """This worker no longer owns the run (it was taken over); its result was discarded."""


def heartbeat(db, c: Claim, now: datetime | None = None) -> None:
    n = db.execute(text("UPDATE job_runs SET heartbeat_at = :now WHERE id = :id AND status = 'RUNNING' "
                        "AND attempts = :a"), {"now": now or utcnow(), "id": c.id, "a": c.attempts}).rowcount
    db.commit()
    if n != 1:
        raise LostClaim(f"{c.job_name} {c.run_date}")


def finish_success(db, c: Claim, result: dict | None, now: datetime | None = None) -> None:
    n = db.execute(text("""
        UPDATE job_runs SET status = 'SUCCEEDED', finished_at = :now, heartbeat_at = :now,
               result = CASE WHEN error IS NULL THEN CAST(:r AS jsonb)
                             ELSE CAST(:r AS jsonb) || jsonb_build_object('previous_error', error,
                                                                           'previous_attempts', attempts - 1)
                        END,
               error = NULL, next_retry_at = NULL
        WHERE id = :id AND status = 'RUNNING' AND attempts = :a"""),
        {"now": now or utcnow(), "r": json.dumps(result or {}, default=str), "id": c.id, "a": c.attempts}).rowcount
    db.commit()
    if n != 1:
        raise LostClaim(f"{c.job_name} {c.run_date}")


def finish_failure(db, c: Claim, error: str, now: datetime | None = None, *, max_attempts: int | None = None,
                   terminal: bool = False) -> None:
    now = now or utcnow()
    max_attempts = config.SCHEDULER_MAX_ATTEMPTS if max_attempts is None else max_attempts
    retry_at = (None if terminal or c.attempts >= max_attempts
                else now + timedelta(seconds=backoff_seconds(c.attempts)))
    n = db.execute(text("""
        UPDATE job_runs SET status = 'FAILED', finished_at = :now, error = :e, next_retry_at = :r
        WHERE id = :id AND status = 'RUNNING' AND attempts = :a"""),
        {"now": now, "e": error[:_ERROR_MAX], "r": retry_at, "id": c.id, "a": c.attempts}).rowcount
    db.commit()
    if n != 1:
        raise LostClaim(f"{c.job_name} {c.run_date}")


def run_job(job_name: str, run_date: date, fn: Callable[[object, Claim], dict | None], *,
            mode: str = REPORT_ONLY, now: datetime | None = None, worker: str | None = None,
            max_attempts: int | None = None, stale_after: int | None = None,
            session_factory=SessionLocal, operator: str | None = None, reason_text: str | None = None) -> Outcome:
    """Claim, run `fn(session, claim)` in a fresh session, record the outcome. Never raises for a job error."""
    book = session_factory()
    try:
        operator, reason_text = clean_operator_input(operator, reason_text)
        if operator:
            worker = f"operator:{operator}"
        c = claim(book, job_name, run_date, mode=mode, worker=worker, max_attempts=max_attempts,
                  stale_after=stale_after, now=now, operator=operator, reason_text=reason_text)
        if c is None:
            return Outcome("SKIPPED", job_name, run_date, reason="not_claimed")
        started = time.perf_counter()
        work = session_factory()
        try:
            result = fn(work, c) or {}
            work.rollback()                     # jobs commit their own work; never leave a transaction open
            if isinstance(result, dict):
                result.setdefault("duration_ms", round((time.perf_counter() - started) * 1000, 2))
        except Exception as exc:                # noqa: BLE001 - recorded, never swallowed silently
            work.rollback()
            msg = f"{type(exc).__name__}: {exc}"
            terminal = is_terminal(exc)
            try:
                finish_failure(book, c, msg, now=now, max_attempts=max_attempts, terminal=terminal)
            except LostClaim:
                _log("job_result_discarded", job=job_name, run_date=run_date, attempts=c.attempts)
                return Outcome("SKIPPED", job_name, run_date, c.attempts, reason="lost_claim")
            _log("job_failed", job=job_name, run_date=run_date, attempts=c.attempts, error=msg,
                 error_type=f"{type(exc).__module__}.{type(exc).__qualname__}",
                 traceback="".join(traceback.format_exception(type(exc), exc, exc.__traceback__)),
                 terminal=terminal, duration_ms=round((time.perf_counter() - started) * 1000, 2))
            _record_check(job_name, "FAILED", msg)
            return Outcome("FAILED", job_name, run_date, c.attempts, error=msg,
                           reason="terminal_operator_required" if terminal else None)
        finally:
            work.close()
        try:
            finish_success(book, c, result, now=now)
        except LostClaim:
            _log("job_result_discarded", job=job_name, run_date=run_date, attempts=c.attempts)
            return Outcome("SKIPPED", job_name, run_date, c.attempts, reason="lost_claim")
        _log("job_succeeded", job=job_name, run_date=run_date, attempts=c.attempts, mode=c.mode,
             duration_ms=round((time.perf_counter() - started) * 1000, 2))
        # A job may report "WARNING" (e.g. an incomplete report-only FX valuation); everything else is "OK".
        check = result.get("check_status", "OK") if isinstance(result, dict) else "OK"
        _record_check(job_name, check, str(result.get("summary") or json.dumps(result, default=str))[:500])
        return Outcome("SUCCEEDED", job_name, run_date, c.attempts, result=result)
    finally:
        book.close()


def _record_check(job_name: str, status: str, detail: str) -> None:
    """Surface the last result of each job on the existing system_checks register (read by /health)."""
    from src.services.trial_balance_service import record_check
    db = SessionLocal()
    try:
        record_check(db, f"scheduler:{job_name}", status, detail[:500])
        db.commit()
    except Exception:                           # noqa: BLE001 - a status write must never fail the job
        db.rollback()
        logger.exception("could not record system check for %s", job_name)
    finally:
        db.close()


# ----------------------------------------------------------------------------- schedule + registry
@dataclass(frozen=True)
class JobSpec:
    name: str
    default_time: str                           # "HH:MM" UTC
    fn: Callable[[object, Claim], dict | None]
    mode: str = REPORT_ONLY


REGISTRY: dict[str, JobSpec] = {}


def register(spec: JobSpec) -> None:
    # system_checks.check_name is VARCHAR(50) and is "scheduler:<name>", so a name is at most 40 characters.
    if not re.fullmatch(r"[a-z][a-z0-9_]{0,39}", spec.name):
        raise ValueError(f"invalid job name {spec.name!r}: use lowercase letters, digits, underscore (max 40)")
    REGISTRY[spec.name] = spec


def parse_hhmm(value: str) -> tuple[int, int]:
    try:
        h, m = value.strip().split(":")
        h, m = int(h), int(m)
        assert 0 <= h <= 23 and 0 <= m <= 59
        return h, m
    except Exception as exc:
        raise ValueError(f"invalid UTC time {value!r}; expected HH:MM") from exc


def scheduled_time(spec: JobSpec) -> tuple[int, int]:
    # An unset OR empty variable (as docker compose passes when unconfigured) means "use the default".
    return parse_hhmm(os.getenv(f"NOVAPAY_SCHEDULE_{spec.name.upper()}_AT") or spec.default_time)


def due_run_date(spec: JobSpec, now: datetime) -> date | None:
    """Today's UTC date once the slot time has passed (also covers a missed slot until midnight UTC)."""
    now = now.astimezone(timezone.utc)
    h, m = scheduled_time(spec)
    return now.date() if (now.hour, now.minute) >= (h, m) else None


def tick(now: datetime | None = None, enabled: tuple[str, ...] | None = None, **kw) -> list[Outcome]:
    """One scheduling pass over the ENABLED jobs. Safe to call repeatedly and from several processes."""
    now = now or utcnow()
    enabled = config.SCHEDULER_ENABLED_JOBS if enabled is None else enabled
    outcomes = []
    for name in enabled:
        spec = REGISTRY.get(name)
        if spec is None:
            _log("job_unknown", job=name)
            continue
        run_date = due_run_date(spec, now)
        if run_date is None:
            continue
        outcomes.append(run_job(name, run_date, spec.fn, mode=spec.mode, now=now, **kw))
    return outcomes
