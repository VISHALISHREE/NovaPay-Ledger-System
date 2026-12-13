#!/usr/bin/env python
"""Manage the monthly warm-archive partitions (ledger_entries_archive).

    python scripts/manage_partitions.py list [--as-of ISO]
    python scripts/manage_partitions.py create [--months-ahead 6]
    python scripts/manage_partitions.py status
    python scripts/manage_partitions.py detach YYYY-MM [--as-of ISO]   (COLD, exported months only)
    python scripts/manage_partitions.py purge-report                   (report only; never deletes)

Never drops a partition and never deletes ledger rows. Exit codes: 0 ok, 1 refused, 2 usage/connection.
"""

import argparse
import json
import sys

from _cli_common import parse_as_of, parse_month, require_database_url


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("list", "status", "purge-report"):
        s = sub.add_parser(name); s.add_argument("--as-of")
    c = sub.add_parser("create"); c.add_argument("--months-ahead", type=int, default=6)
    c.add_argument("--as-of")
    d = sub.add_parser("detach"); d.add_argument("month"); d.add_argument("--as-of")
    args = p.parse_args(argv)
    require_database_url()

    from src.database import SessionLocal
    from src.errors import ApiError
    from src.services import archive_service as svc

    as_of = parse_as_of(getattr(args, "as_of", None))
    db = SessionLocal()
    try:
        if args.cmd == "list":
            for r in svc.list_partitions(db, as_of):
                print(f"{r['partition']:34} rows={r['rows']:<8} tier={r['tier']:<5} "
                      f"archived={r['archived']!s:<5} cold={r['cold_exported']}")
        elif args.cmd == "status":
            print(json.dumps(svc.partition_status(db, as_of)))
        elif args.cmd == "purge-report":
            print(json.dumps(svc.purge_candidates(db, as_of), indent=2))
        elif args.cmd == "create":
            made = svc.create_partitions(db, args.months_ahead, as_of, include_live=True)   # archive AND live ledger partitions
            db.commit()
            print("created: " + (", ".join(made) if made else "(none - all present)"))
        else:
            y, m = parse_month(args.month)
            print(json.dumps(svc.detach_partition(db, y, m, as_of)))
            db.commit()
    except ApiError as exc:
        db.rollback()
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        db.rollback()
        print(f"ERROR: {type(exc).__name__}", file=sys.stderr)
        return 2
    finally:
        db.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
