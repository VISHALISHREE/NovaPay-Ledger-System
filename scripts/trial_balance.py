#!/usr/bin/env python
"""Verify the NovaPay trial balance from the command line (read-only).

Usage:
    python scripts/trial_balance.py [--as-of DATE_OR_DATETIME] [--journal-sample N] [--json]

Reuses the application's own trial-balance calculation (trial_balance_service.generate_trial_balance) and its
UNBALANCED_JOURNAL audit check (anomaly_service); no accounting is recomputed here. By default the trial balance is
computed from the ledger itself as of now (UTC), not from the balance-snapshot cache, so the result is independent of the cache.

Reports, separately for every currency, total debits, total credits and the difference, then lists journals whose debits and
credits differ in some currency (the unbalanced-journal check covers the whole ledger regardless of --as-of).

Exit codes: 0 every currency balanced and no unbalanced journal, 1 verification failed, 2 usage/connection error.
Connects with DATABASE_URL, runs in a READ ONLY transaction and never writes; the URL is never printed.
"""

import argparse
import json
import os
import sys
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for candidate in (os.path.join(ROOT, "backend"), ROOT):  # host / container
    if os.path.isdir(os.path.join(candidate, "app")) and candidate not in sys.path:
        sys.path.insert(0, candidate)


def verify(db, as_of=None, journal_sample=25) -> dict:
    """Run the trial-balance verification on an open session. Returns the structured result (see `status`)."""

    from app.services.anomaly_service import CHECKS, _run
    from app.services.trial_balance_service import generate_trial_balance

    as_of = as_of or datetime.now(timezone.utc)
    report = generate_trial_balance(db, as_of=as_of)
    severity, description, sql = CHECKS["UNBALANCED_JOURNAL"]
    journals = _run(db, "UNBALANCED_JOURNAL", severity, description, sql, journal_sample)

    balanced = report["balanced"] and journals["count"] == 0
    return {
        "status": "BALANCED" if balanced else "UNBALANCED",
        "as_of": as_of.isoformat(),
        "source": report["source"],
        "currencies": report["totals_by_currency"],
        "accounts": len(report["accounts"]),
        "unbalanced_journals": {"count": journals["count"], "samples": journals["samples"]},
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--as-of", help="ISO date (end of that UTC day) or datetime; default: now")
    parser.add_argument("--journal-sample", type=int, default=25, help="how many unbalanced journals to list (default 25)")
    parser.add_argument("--json", action="store_true", help="print the full result as JSON")
    args = parser.parse_args(argv)

    if not os.getenv("DATABASE_URL"):
        print("ERROR: DATABASE_URL is not set.", file=sys.stderr)
        return 2

    try:
        from sqlalchemy import text

        from app.database import SessionLocal
        from app.errors import ApiError
        from app.services.trial_balance_service import parse_as_of

        try:
            as_of = parse_as_of(args.as_of)
        except ApiError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2
        db = SessionLocal()
        try:
            db.execute(text("SET TRANSACTION READ ONLY"))
            result = verify(db, as_of, max(args.journal_sample, 0))
        finally:
            db.rollback()
            db.close()
    except Exception as exc:  # connection/driver problems; no URL in output
        print(f"ERROR: could not verify ({type(exc).__name__}).", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(result, indent=2, default=str))
    else:
        print(f"Status: {result['status']}   as of {result['as_of']}   source: {result['source']}")
        print(f"{'Currency':<9}{'Total debits':>22}{'Total credits':>22}{'Difference':>18}  Balanced")
        for c in result["currencies"]:
            print(f"{c['currency']:<9}{c['total_debits']:>22}{c['total_credits']:>22}{c['difference']:>18}  "
                  f"{'yes' if c['balanced'] else 'NO'}")
        uj = result["unbalanced_journals"]
        print(f"Unbalanced journals: {uj['count']}")
        for s in uj["samples"]:
            print(f"  journal {s['journal_id']} {s['currency']}: debits {s['debits']} credits {s['credits']}")
    return 0 if result["status"] == "BALANCED" else 1


if __name__ == "__main__":
    sys.exit(main())
