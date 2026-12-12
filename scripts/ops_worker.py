#!/usr/bin/env python
"""NovaPay operations worker: the background jobs that run every few seconds/minutes.

    python scripts/ops_worker.py once       # one pass, print the summary as JSON, exit
    python scripts/ops_worker.py run        # loop forever (NOVAPAY_OPS_WORKER_POLL_SECONDS, default 15)
    python scripts/ops_worker.py scan       # verify the hash chain and quarantine failing entries (read-mostly)

Jobs per pass: (1) mark stale PROCESSING idempotency keys FAILED (spec A9.3, older than 5 minutes),
(2) retry queued payments whose gateway call failed, dead-lettering after the maximum attempts (spec A10.5).
Exit codes: 0 ok, 2 usage/connection.
"""

import argparse
import json
import logging
import os
import sys
import time

from _cli_common import require_database_url


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("command", choices=["once", "run", "scan"])
    args = p.parse_args(argv)
    require_database_url()
    logging.basicConfig(level=logging.INFO, format="%(message)s")

    from app.services import ops_jobs

    if args.command == "once":
        print(json.dumps(ops_jobs.run_cycle(), default=str))
        return 0
    if args.command == "scan":
        from app.database import SessionLocal
        from app.services import quarantine_service
        db = SessionLocal()
        try:
            print(json.dumps(quarantine_service.scan_and_quarantine(db, "SYSTEM:ops-worker"), default=str))
        finally:
            db.close()
        return 0
    poll = int(os.getenv("NOVAPAY_OPS_WORKER_POLL_SECONDS", "15"))
    while True:
        try:
            print(json.dumps(ops_jobs.run_cycle(), default=str), flush=True)
        except Exception as exc:                          # keep the worker alive; the next pass retries
            print(json.dumps({"event": "ops_worker_error", "error": type(exc).__name__}), file=sys.stderr, flush=True)
        time.sleep(poll)


if __name__ == "__main__":
    sys.exit(main())
