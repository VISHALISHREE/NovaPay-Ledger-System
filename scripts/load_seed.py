#!/usr/bin/env python
"""Create funded customer wallets for the k6 load tests (backend/tests/load/*.js) and write them as JSON.

    python scripts/load_seed.py OUT.json --wallets 2 --balance 10000

Writes {"wallets": [{"id": 12, "owner": "K6USER_ab12cd34"}, ...], "hot_account": <id of SYS-2001>}. Funding is a raw journal
posted through ledger_service (as the test fixtures do). Refuses to run against any database named `novapay` (the live one).
"""
import argparse
import json
import sys
import uuid
from decimal import Decimal

from _cli_common import require_database_url


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("out")
    p.add_argument("--wallets", type=int, default=1)
    p.add_argument("--balance", default="0")
    args = p.parse_args()
    require_database_url()
    import os
    url = os.environ["DATABASE_URL"]
    if url.rstrip("/").rsplit("/", 1)[-1].split("?")[0] == "novapay":
        print("REFUSED: this seeds test wallets and must not run against the live `novapay` database", file=sys.stderr)
        return 2
    from sqlalchemy import text

    from app.database import SessionLocal
    from app.services.ledger_service import post_transaction

    db = SessionLocal()
    out = []
    try:
        cat = db.execute(text("SELECT id FROM account_catalog WHERE account_code = '1001'")).scalar_one()
        liab = db.execute(text("SELECT id FROM financial_accounts WHERE account_number = 'SYS-2001'")).scalar_one()
        for _ in range(args.wallets):
            sfx = uuid.uuid4().hex[:8]
            owner = f"K6USER_{sfx}"
            wid = db.execute(text("""INSERT INTO financial_accounts (account_number, catalog_id, owner_reference, currency, status)
                                     VALUES (:n, :c, :o, 'INR', 'ACTIVE') RETURNING id"""),
                             {"n": f"K6-W-{sfx}", "c": cat, "o": owner}).scalar_one()
            db.commit()
            if Decimal(args.balance) > 0:
                post_transaction(db=db, transaction_type="CUSTOMER_DEPOSIT", idempotency_key=f"K6-FUND-{sfx}",
                                 entries=[{"account_id": wid, "entry_type": "DEBIT", "amount": args.balance, "currency": "INR", "metadata": {}},
                                          {"account_id": liab, "entry_type": "CREDIT", "amount": args.balance, "currency": "INR", "metadata": {}}],
                                 created_by="K6_SETUP", description="k6 load-test funding")
            out.append({"id": wid, "owner": owner})
    finally:
        db.close()
    with open(args.out, "w", encoding="utf8") as fh:
        json.dump({"wallets": out, "hot_account": liab}, fh)
    print(json.dumps({"wallets": len(out), "balance": args.balance}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
