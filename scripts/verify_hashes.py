#!/usr/bin/env python
"""Verify the NovaPay ledger hash chain from the command line (read-only).

Usage:
    python scripts/verify_hashes.py [--start-date D] [--end-date D] [--json]

Connects with DATABASE_URL. Exit codes: 0 verified, 1 integrity failure,
2 usage/connection error. The script runs inside a READ ONLY transaction and
never writes to the database. DATABASE_URL is never printed.
"""

import argparse
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for candidate in (os.path.join(ROOT, "backend"), ROOT):  # host / container
    if os.path.isdir(os.path.join(candidate, "app")) and candidate not in sys.path:
        sys.path.insert(0, candidate)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--start-date", help="ISO date/datetime (created_at >=)")
    parser.add_argument("--end-date", help="ISO date (inclusive) or datetime")
    parser.add_argument("--json", action="store_true", help="print the full report as JSON")
    args = parser.parse_args(argv)

    if not os.getenv("DATABASE_URL"):
        print("ERROR: DATABASE_URL is not set.", file=sys.stderr)
        return 2

    try:
        from sqlalchemy import text

        from app.database import SessionLocal
        from app.errors import ApiError
        from app.routes.audit import _parse_bound
        from app.services.audit_service import verify_chain

        start = _parse_bound(args.start_date, "start_date", False)
        end = _parse_bound(args.end_date, "end_date", True)
        if start and end and start > end:
            print("ERROR: start-date is after end-date.", file=sys.stderr)
            return 2

        db = SessionLocal()
        try:
            db.execute(text("SET TRANSACTION READ ONLY"))
            result = verify_chain(db, start, end)
        finally:
            db.rollback()
            db.close()
    except ApiError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # connection/driver problems; no URL in output
        print(f"ERROR: could not verify ({type(exc).__name__}).", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(result, indent=2, default=str))
    else:
        scope = result["scope"]
        span = scope["verified_span"]
        print(f"Status:            {result['status']}")
        print(f"Ledger entries:    {result['ledger_total_entries']}")
        print(f"Entries scanned:   {result['total_entries']}"
              + (f" (positions {span['from']}-{span['to']})" if span else ""))
        print(f"Verified entries:  {result['verified_entries']}")
        print(f"Failed checks:     {result['failed_checks']}")
        print(f"Last position:     {result['last_position']}")
        if result["failed_positions"]:
            print("Failed positions:  "
                  + ", ".join(map(str, result["failed_positions"])))
        for err in result["errors"]:
            where = err.get("chain_position", "-")
            print(f"  [{err['type']}] position {where}: {err['message']}")

    return 0 if result["status"] == "VERIFIED" else 1


if __name__ == "__main__":
    sys.exit(main())
