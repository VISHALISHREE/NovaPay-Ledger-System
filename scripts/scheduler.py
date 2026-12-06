#!/usr/bin/env python
"""NovaPay job scheduler (ADR-008 Decision 3). UTC only; nothing runs unless enabled.

    python scripts/scheduler.py run                       # loop forever; polls every NOVAPAY_SCHEDULER_POLL_SECONDS
    python scripts/scheduler.py tick [--now ISO]          # one pass over the enabled jobs, then exit
    python scripts/scheduler.py once JOB [--date YYYY-MM-DD]   # claim-and-run one job now (still duplicate-guarded)
    python scripts/scheduler.py retry JOB --date YYYY-MM-DD --operator NAME [--reason TEXT]
                                                          # explicit retry of a FAILED run after investigation;
                                                          # audited in job_run_events (reason optional)
    python scripts/scheduler.py history JOB [--date YYYY-MM-DD]   # the operator-retry audit trail
    python scripts/scheduler.py status [--days N]         # recent job_runs
    python scripts/scheduler.py jobs                      # registered jobs and their UTC times

Enable jobs with NOVAPAY_SCHEDULER_JOBS=job1,job2. Several scheduler processes may run at once: job_runs
UNIQUE(job_name, run_date) allows only one to run a given job for a given UTC date. A job whose mode is
REPORT_ONLY computes and records and posts nothing. Exit codes: 0 ok, 1 a job failed, 2 usage/connection.
"""

import argparse
import json
import logging
import sys
import time
from datetime import date, datetime, timezone

from _cli_common import parse_as_of, require_database_url


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run")
    t = sub.add_parser("tick"); t.add_argument("--now")
    o = sub.add_parser("once"); o.add_argument("job"); o.add_argument("--date")
    r = sub.add_parser("retry"); r.add_argument("job"); r.add_argument("--date", required=True)
    r.add_argument("--operator", required=True); r.add_argument("--reason", default=None)
    h = sub.add_parser("history"); h.add_argument("job"); h.add_argument("--date")
    s = sub.add_parser("status"); s.add_argument("--days", type=int, default=7)
    sub.add_parser("jobs")
    args = p.parse_args(argv)
    require_database_url()

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    from app import config
    from app.database import SessionLocal
    from app.services import scheduler_service as svc
    import app.services.scheduled_jobs  # noqa: F401  (registers the jobs)
    from sqlalchemy import text

    if args.cmd == "jobs":
        for name, spec in sorted(svc.REGISTRY.items()):
            h, m = svc.scheduled_time(spec)
            on = "enabled" if name in config.SCHEDULER_ENABLED_JOBS else "disabled"
            print(f"{name:28} {h:02d}:{m:02d} UTC  mode={spec.mode:12} {on}")
        return 0

    if args.cmd == "status":
        db = SessionLocal()
        try:
            rows = db.execute(text("""
                SELECT job_name, run_date, status, mode, attempts, started_at, finished_at, error, next_retry_at
                FROM job_runs WHERE run_date >= (now() AT TIME ZONE 'UTC')::date - :n
                ORDER BY run_date DESC, job_name"""), {"n": args.days}).all()
            for r in rows:
                note = "  ** OPERATOR ACTION REQUIRED (no automatic retry) **" if r[2] == "FAILED" and r[8] is None else ""
                print(f"{r[0]:28} {r[1]} {r[2]:9} {r[3]:12} attempts={r[4]} error={(r[7] or '')[:80]}{note}")
            return 0
        finally:
            db.close()

    if args.cmd == "once":
        spec = svc.REGISTRY.get(args.job)
        if spec is None:
            print(f"ERROR: unknown job {args.job!r}; see `jobs`.", file=sys.stderr)
            return 2
        run_date = date.fromisoformat(args.date) if args.date else svc.utcnow().date()
        out = svc.run_job(spec.name, run_date, spec.fn, mode=spec.mode)
        print(json.dumps(out.__dict__, default=str))
        return 1 if out.status == "FAILED" else 0

    if args.cmd == "history":
        db = SessionLocal()
        try:
            for e in svc.operator_events(db, args.job, date.fromisoformat(args.date) if args.date else None):
                print(f"{e['run_date']} attempt={e['attempt']} {e['event_type']} by={e['operator']} "
                      f"at={e['created_at']} reason={e['reason']!r} replaced={e['previous_status']}"
                      f"(attempt {e['previous_attempts']}): {(e['previous_error'] or '')[:120]}")
            return 0
        finally:
            db.close()

    if args.cmd == "retry":
        spec = svc.REGISTRY.get(args.job)
        if spec is None:
            print(f"ERROR: unknown job {args.job!r}; see `jobs`.", file=sys.stderr)
            return 2
        try:
            operator, reason = svc.clean_operator_input(args.operator, args.reason)
        except ValueError as exc:
            print(f"ERROR: {exc}.", file=sys.stderr)
            return 2
        out = svc.run_job(spec.name, date.fromisoformat(args.date), spec.fn, mode=spec.mode,
                          operator=operator, reason_text=reason)
        print(json.dumps(out.__dict__, default=str))
        return 1 if out.status == "FAILED" else 0

    if args.cmd == "tick":
        outs = svc.tick(now=parse_as_of(args.now))
        for out in outs:
            print(json.dumps(out.__dict__, default=str))
        return 1 if any(o.status == "FAILED" for o in outs) else 0

    # run
    print(f"scheduler started; jobs={list(config.SCHEDULER_ENABLED_JOBS) or 'NONE ENABLED'} "
          f"poll={config.SCHEDULER_POLL_SECONDS}s (UTC)", flush=True)
    while True:
        try:
            svc.tick()
        except Exception:                      # noqa: BLE001 - the loop must survive a bad pass
            logging.getLogger("novapay.scheduler").exception("tick failed")
        time.sleep(config.SCHEDULER_POLL_SECONDS)


if __name__ == "__main__":
    sys.exit(main())
