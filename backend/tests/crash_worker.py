"""Worker process for the crash-recovery tests (P1 Step 2 Stage 7). NOT a test module.

Runs ONE call of the real `transaction_executor.process_transaction` in its own OS process and can pause at a named
lifecycle point so the parent test can inspect the database and then terminate the process with an operating-system
kill (TerminateProcess on Windows, SIGKILL on Linux). No Python `finally`/`atexit` code runs when that happens.

    python crash_worker.py --user U --key K --body-file F [--point POINT] [--release-file R] [--go-file G]

Points (all patch only the module-level names inside transaction_executor; no application code is edited):
  after_processing      right after the idempotency bookkeeping INSERT (status PROCESSING, uncommitted) succeeded
  before_commit         inside post_transaction, entries written and chain advanced, immediately before COMMIT
  after_journal_commit  the journal transaction has COMMITTED; the idempotency row is not yet COMPLETED/committed
  after_idem_commit     the idempotency row (COMPLETED) has COMMITTED; the response has not been returned
  exception_before_commit  SIMULATED failure, NOT a kill: raises RuntimeError at the before_commit position so the
                        application's own rollback path runs (contrast with the OS-level kill of the other points)

At a point the worker prints `REACHED <point>` and waits until the release file exists (then it continues normally)
or it is killed. Output protocol on stdout: `REACHED ...`, then `RESULT {json}` or `APIERROR {json}` or `CRASH {json}`.

Safety: the worker refuses to start unless the target database name starts with `novapay_crash_`.
"""

import argparse
import json
import os
import sys
import time
from pathlib import Path

from sqlalchemy.engine import make_url

_url = os.environ.get("DATABASE_URL", "")
_db = make_url(_url).database if _url else None
if not _db or not _db.startswith("novapay_crash_"):
    print(f"REFUSED worker only runs against a disposable 'novapay_crash_*' database, not {_db!r}", flush=True)
    sys.exit(3)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--user", required=True)
    ap.add_argument("--key", required=True)
    ap.add_argument("--body-file", required=True)
    ap.add_argument("--point", default="")
    ap.add_argument("--release-file", default="")
    ap.add_argument("--go-file", default="", help="wait until this file exists before starting (concurrent starts)")
    ap.add_argument("--forbid-build", action="store_true",
                    help="handler.build/check_limits must NOT run: they print BUILD_CALLED/CHECK_LIMITS_CALLED and raise")
    ap.add_argument("--allow-colon-key", action="store_true",
                    help="disable the ':' client-key check, emulating a client of a version that allowed it")
    ap.add_argument("--legacy-null-hash", action="store_true",
                    help="post_transaction drops request_hash, emulating a journal posted before migration 026")
    a = ap.parse_args()

    from app.errors import ApiError
    from app.services import transaction_executor as te

    def reached(point):
        print(f"REACHED {point}", flush=True)
        while not (a.release_file and Path(a.release_file).exists()):
            time.sleep(0.05)                    # killed by the parent while waiting (or released)

    if a.allow_colon_key:
        te._check_key_charset = lambda k: None

    if a.legacy_null_hash:
        real_legacy_post = te.post_transaction

        def legacy_post(db, **kw):
            kw.pop("request_hash", None)
            return real_legacy_post(db, **kw)
        te.post_transaction = legacy_post

    if a.forbid_build:
        real_get_handler = te.get_handler

        class _Guard:
            def __init__(self, h):
                self._h = h

            def __getattr__(self, name):
                return getattr(self._h, name)

            def build(self, *args, **kw):
                print("BUILD_CALLED", flush=True)
                raise RuntimeError("handler.build must not run on the recovery path")

            def check_limits(self, *args, **kw):
                print("CHECK_LIMITS_CALLED", flush=True)
                raise RuntimeError("handler.check_limits must not run on the recovery path")
        te.get_handler = lambda t: (lambda h: _Guard(h) if h else None)(real_get_handler(t))

    if a.point == "after_processing":
        real = te._acquire

        def acquire(*args, **kw):
            out = real(*args, **kw)
            if out[0] == "OWN":
                reached("after_processing")
            return out
        te._acquire = acquire
    elif a.point in ("before_commit", "exception_before_commit"):
        real_post = te.post_transaction

        def post(db, **kw):
            inner = kw.get("before_commit")

            def hook(d, journal_id):
                if inner:
                    inner(d, journal_id)
                if a.point == "exception_before_commit":
                    raise RuntimeError("simulated failure before commit")
                reached("before_commit")
            kw["before_commit"] = hook
            return real_post(db, **kw)
        te.post_transaction = post
    elif a.point == "after_journal_commit":
        real_exec = te._execute

        def execute(*args, **kw):
            journal_id = real_exec(*args, **kw)
            reached("after_journal_commit")
            return journal_id
        te._execute = execute
    elif a.point == "after_idem_commit":
        real_log = te._log

        def log(handler, user_id, key, response, status, started, error=None):
            if status == "POSTED":
                reached("after_idem_commit")
            return real_log(handler, user_id, key, response, status, started, error)
        te._log = log
    elif a.point:
        print(f"REFUSED unknown point {a.point}", flush=True)
        return 4

    body = json.loads(Path(a.body_file).read_text(encoding="utf-8"))
    if a.go_file:
        print("READY", flush=True)                  # imports done; the parent starts every racer at once
    while a.go_file and not Path(a.go_file).exists():
        time.sleep(0.01)
    try:
        result = te.process_transaction(a.user, a.key, body)
    except ApiError as exc:
        print("APIERROR " + json.dumps({"status": exc.status, "error_type": exc.error_type, "code": exc.code,
                                        "message": exc.message}), flush=True)
        return 0
    except Exception as exc:                    # noqa: BLE001 - reported to the parent, which asserts on it
        print("CRASH " + json.dumps({"type": type(exc).__name__, "message": str(exc)[:300]}), flush=True)
        return 1
    print("RESULT " + json.dumps({"status": result.status_code, "replayed": result.replayed,
                                  "journal_id": (result.body or {}).get("journal_id"),
                                  "entries": len((result.body or {}).get("entries", []))}), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
