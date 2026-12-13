#!/usr/bin/env python
"""Nightly liquidity stress test: withdraw 40% of customer deposits through the real engine, then verify consistency.

    python scripts/liquidity_stress.py --i-know-this-posts-withdrawals [--fraction 0.40] [--currency INR] [--workers 8]
                                       [--no-hash-chain]

POSTS REAL WITHDRAWAL JOURNALS. Run it only against a restored copy or a test database. It refuses to run if DATABASE_URL
names the database "novapay" (the live database) and without the explicit flag. Exit code 0 = all integrity checks passed,
1 = a check failed or an unexpected error occurred, 2 = usage/refused.
"""

import argparse
import json
import sys
from decimal import Decimal
from urllib.parse import urlparse

from _cli_common import require_database_url


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--i-know-this-posts-withdrawals", action="store_true", dest="confirmed")
    p.add_argument("--fraction", default="0.40")
    p.add_argument("--currency", default="INR")
    p.add_argument("--workers", type=int, default=8)
    p.add_argument("--no-hash-chain", action="store_true")
    args = p.parse_args(argv)
    require_database_url()
    import os
    url = os.environ["DATABASE_URL"]
    dbname = urlparse(url.replace("postgresql+psycopg", "postgresql")).path.lstrip("/")
    if not args.confirmed or dbname == "novapay":
        print(json.dumps({"refused": True, "reason": "needs --i-know-this-posts-withdrawals and a database other than 'novapay'"}))
        return 2
    from src.database import SessionLocal
    from src.services import liquidity_stress
    report = liquidity_stress.run(SessionLocal, Decimal(args.fraction), args.currency.upper(), None, args.workers,
                                  not args.no_hash_chain)
    print(json.dumps(report, indent=2, default=str))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
