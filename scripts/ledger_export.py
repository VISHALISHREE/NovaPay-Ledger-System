#!/usr/bin/env python
"""Tamper-evident ledger export for regulators, and its offline verifier.

    python scripts/ledger_export.py export YYYY-MM-DD YYYY-MM-DD --out FILE.json     (needs DATABASE_URL; read-only)
    python scripts/ledger_export.py verify FILE.json [--key-env NOVAPAY_EXPORT_SIGNING_KEY]   (no database needed)

`verify` recomputes every entry hash, the hash links, the content digest and (with the key) the manifest signature, and
reports the first failing chain position. Exit codes: 0 valid, 1 invalid, 2 usage/connection.
"""

import argparse
import json
import os
import sys
from datetime import date

from _cli_common import ROOT  # noqa: F401  (sets sys.path)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("export")
    e.add_argument("from_date"); e.add_argument("to_date"); e.add_argument("--out", required=True)
    v = sub.add_parser("verify")
    v.add_argument("path"); v.add_argument("--key-env", default=None)
    args = p.parse_args(argv)

    if args.cmd == "verify":
        os.environ.setdefault("DATABASE_URL", "postgresql+psycopg://unused/unused")     # imports only; no connection is made
        from src.services import ledger_export
        with open(args.path, encoding="utf-8") as f:
            bundle = json.load(f)
        key = os.environ.get(args.key_env) if args.key_env else None
        result = ledger_export.verify_export(bundle, key)
        print(json.dumps(result, indent=2))
        return 0 if result["valid"] else 1

    if not os.getenv("DATABASE_URL"):
        print("ERROR: DATABASE_URL is not set.", file=sys.stderr)
        return 2
    from src import config
    from src.database import SessionLocal
    from src.services import ledger_export
    db = SessionLocal()
    try:
        db.execute(__import__("sqlalchemy").text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
        bundle = ledger_export.build_export(db, date.fromisoformat(args.from_date), date.fromisoformat(args.to_date),
                                            config.EXPORT_SIGNING_KEY, config.EXPORT_SIGNING_KEY_ID)
    finally:
        db.rollback()
        db.close()
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(bundle, f, separators=(",", ":"))
    m = bundle["manifest"]
    print(json.dumps({"written": args.out, "entries": m["entries"], "entries_in_period": m["entries_in_period"],
                      "server_verification": m["server_verification"]["status"], "signed": m["signature"] is not None}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
