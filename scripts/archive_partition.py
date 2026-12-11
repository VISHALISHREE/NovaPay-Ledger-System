#!/usr/bin/env python
"""Archive, verify, export and restore ledger months. NEVER deletes hot rows.

    python scripts/archive_partition.py archive  YYYY-MM [--as-of ISO] [--dry-run]
    python scripts/archive_partition.py verify   YYYY-MM
    python scripts/archive_partition.py export-cold YYYY-MM --out-dir DIR [--as-of ISO] [--format csv|parquet]
    python scripts/archive_partition.py verify-file DIR/ledger_YYYY_MM.csv.gz   (or .parquet)
    python scripts/archive_partition.py restore  DIR/ledger_YYYY_MM.csv.gz [--dry-run]   (or .parquet)

CSV is the default. --format parquet needs the optional pyarrow package (backend/requirements-parquet.txt);
without it the command is refused (exit 1) before anything is written.

--as-of simulates the clock to exercise the retention policy (hot 90d, warm 7y,
cold beyond). Exit codes: 0 ok, 1 refused/failed verification, 2 usage/connection.
"""

import argparse
import json
import sys

from _cli_common import parse_as_of, parse_month, require_database_url


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("archive"); a.add_argument("month"); a.add_argument("--as-of")
    a.add_argument("--dry-run", action="store_true")
    v = sub.add_parser("verify"); v.add_argument("month")
    e = sub.add_parser("export-cold"); e.add_argument("month")
    e.add_argument("--out-dir", required=True); e.add_argument("--as-of")
    e.add_argument("--format", choices=["csv", "parquet"], default="csv")
    vf = sub.add_parser("verify-file"); vf.add_argument("path")
    r = sub.add_parser("restore"); r.add_argument("path"); r.add_argument("--dry-run", action="store_true")
    args = p.parse_args(argv)

    if args.cmd == "verify-file":                      # offline, no database
        from _cli_common import ROOT  # noqa: F401  (sets sys.path)
        import os
        os.environ.setdefault("DATABASE_URL", "postgresql+psycopg://unused/unused")
        from app.errors import ApiError
        from app.services.archive_service import verify_cold_file
        try:
            res = verify_cold_file(args.path)
        except ApiError as exc:
            print(f"REFUSED: {exc}", file=sys.stderr)
            return 1
        print(json.dumps(res, indent=2))
        return 0 if res["status"] == "VERIFIED" else 1

    require_database_url()
    from app.database import SessionLocal
    from app.errors import ApiError
    from app.services import archive_service as svc

    db = SessionLocal()
    actor = "SYSTEM:archive-cli"
    try:
        if args.cmd == "archive":
            y, m = parse_month(args.month)
            manifest, created = svc.archive_month(db, y, m, actor, parse_as_of(args.as_of))
            print(json.dumps({"created": created, "rows": manifest["row_count"],
                              "chain_range": [manifest["min_chain_position"], manifest["max_chain_position"]],
                              "content_digest": manifest["content_digest"].strip(),
                              "dry_run": args.dry_run}, indent=2))
            (db.rollback if args.dry_run else db.commit)()
            return 0
        if args.cmd == "verify":
            y, m = parse_month(args.month)
            res = svc.verify_archive(db, y, m)
            print(json.dumps(res, indent=2, default=str))
            return 0 if res["status"] == "VERIFIED" else 1
        if args.cmd == "export-cold":
            y, m = parse_month(args.month)
            res = svc.export_cold(db, y, m, args.out_dir, actor, parse_as_of(args.as_of), fmt=args.format)
            db.commit()
            print(json.dumps(res, indent=2))
            return 0
        res = svc.restore_from_cold(db, args.path, actor)       # restore
        (db.rollback if args.dry_run else db.commit)()
        print(json.dumps({**res, "dry_run": args.dry_run}, indent=2))
        return 0
    except ApiError as exc:
        db.rollback()
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        db.rollback()
        print(f"ERROR: {type(exc).__name__}: {str(exc)[:200]}", file=sys.stderr)
        return 2
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
