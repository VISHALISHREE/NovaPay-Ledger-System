#!/usr/bin/env python3
"""Benchmark helper for an EPHEMERAL benchmark database (never the live ledger).

  python scripts/benchmark_stage8.py generate --journals 250000 --wallets 2000
  python scripts/benchmark_stage8.py queries --label before [--repeat 5]

`generate` bulk-inserts synthetic POSTED journals (2 balanced entries each) with explicit chain
positions. Hashes are left NULL, so the data is for QUERY-PERFORMANCE measurement only - it is not
hash-verifiable and must never be used as ledger data. It refuses to run unless the database already
holds no ledger entries (so it cannot pollute a real ledger) and the name contains 'bench'
unless --i-know-this-is-disposable is given.

`queries` times the real service functions (median/min over --repeat runs) and prints JSON lines.
"""
import argparse
import json
import statistics
import sys
import time
from datetime import datetime, timezone

import _cli_common as c

c.require_database_url()
from sqlalchemy import text  # noqa: E402

from app.database import SessionLocal  # noqa: E402


def generate(a) -> int:
    db = SessionLocal()
    try:
        name = db.execute(text("SELECT current_database()")).scalar()
        if "bench" not in name and not a.i_know_this_is_disposable:
            print(f"REFUSED: database '{name}' does not look disposable.")
            return 1
        if db.execute(text("SELECT count(*) FROM ledger_entries")).scalar():
            print("REFUSED: ledger_entries is not empty.")
            return 1
        cat = db.execute(text("SELECT id FROM account_catalog WHERE account_code='1001'")).scalar_one()
        t0 = time.perf_counter()
        db.execute(text("""
            INSERT INTO financial_accounts (account_number, catalog_id, owner_reference, currency, status)
            SELECT 'BENCH-W-' || g, :c, 'BENCH_USER_' || g, 'INR', 'ACTIVE'
            FROM generate_series(1, :n) g"""), {"c": cat, "n": a.wallets})
        cash = db.execute(text("SELECT id FROM financial_accounts WHERE account_number='SYS-1001'")).scalar_one()
        liab = db.execute(text("SELECT id FROM financial_accounts WHERE account_number='SYS-2001'")).scalar_one()
        db.execute(text("""
            INSERT INTO journal_transactions
              (journal_id, transaction_type, idempotency_key, description, created_by, status,
               created_at, posted_at)
            SELECT md5('j' || g)::uuid, 'CUSTOMER_DEPOSIT', 'bench-j-' || g, 'bench deposit', 'BENCH', 'POSTED',
                   now() - make_interval(secs => (:n - g) * 20), now() - make_interval(secs => (:n - g) * 20)
            FROM generate_series(1, :n) g"""), {"n": a.journals})
        wallet_ids = f"(SELECT array_agg(id ORDER BY id) FROM financial_accounts WHERE account_number LIKE 'BENCH-W-%')"
        # entry 1: Dr customer wallet (asset), entry 2: Cr SYS-2001 liability. SYS-2001 therefore
        # receives one entry per journal (the hot account); each wallet receives ~journals/wallets.
        db.execute(text(f"""
            INSERT INTO ledger_entries
              (journal_id, account_id, entry_type, amount, currency, effective_date, posted_at, created_by,
               idempotency_key, chain_position, metadata)
            SELECT md5('j' || g)::uuid,
                   CASE WHEN k = 1 THEN w.ids[1 + (g % :w)] ELSE :liab END,
                   CASE WHEN k = 1 THEN 'DEBIT' ELSE 'CREDIT' END,
                   (10 + (g % 990))::numeric(19,4), 'INR',
                   now() - make_interval(secs => (:n - g) * 20), now(), 'BENCH',
                   'bench-e-' || g || '-' || k, (g - 1) * 2 + k, '{{}}'::jsonb
            FROM generate_series(1, :n) g CROSS JOIN generate_series(1, 2) k
                 CROSS JOIN LATERAL (SELECT {wallet_ids} AS ids) w"""),
                   {"n": a.journals, "w": a.wallets, "liab": liab})
        db.execute(text("""
            UPDATE ledger_chain_state SET last_position = (SELECT max(chain_position) FROM ledger_entries)
            WHERE id = 1"""))
        db.commit()
        n = db.execute(text("SELECT count(*) FROM ledger_entries")).scalar()
        db.execute(text("ANALYZE"))
        db.commit()
        print(json.dumps({"generated_entries": n, "cash_account": cash, "liability_account": liab,
                          "seconds": round(time.perf_counter() - t0, 1)}))
        return 0
    finally:
        db.close()


def timeit(fn, repeat):
    runs = []
    for _ in range(repeat):
        t = time.perf_counter()
        fn()
        runs.append((time.perf_counter() - t) * 1000)
    return {"median_ms": round(statistics.median(runs), 1), "min_ms": round(min(runs), 1),
            "max_ms": round(max(runs), 1)}


def queries(a) -> int:
    from app.services import report_service as rs
    from app.services.snapshot_service import create_snapshot
    from app.services.trial_balance_service import generate_trial_balance

    db = SessionLocal()
    try:
        liab = db.execute(text("SELECT id FROM financial_accounts WHERE account_number='SYS-2001'")).scalar_one()
        wallet = db.execute(text("SELECT id FROM financial_accounts WHERE account_number='BENCH-W-7'")).scalar()
        total = db.execute(text("SELECT count(*) FROM ledger_entries")).scalar()
        hot_n = db.execute(text("SELECT count(*) FROM ledger_entries WHERE account_id=:a"), {"a": liab}).scalar()
        mid = max(1, hot_n // 50 // 4)   # a page about a quarter of the way in
        end = datetime.now(timezone.utc)
        cases = {
            "statement_hot_page1": lambda: rs.account_statement(db, liab, page=1, page_size=50),
            "statement_hot_deep_page": lambda: rs.account_statement(db, liab, page=mid, page_size=50),
            "statement_wallet_page1": lambda: rs.account_statement(db, wallet, page=1, page_size=50),
            "balance_hot_account": lambda: rs.balance_as_of(db, liab),
            "trial_balance": lambda: generate_trial_balance(db),
            "balance_sheet": lambda: rs.balance_sheet(db),
            "income_statement": lambda: rs.income_statement(db),
            "snapshot_create": lambda: (create_snapshot(db, "ADMIN-bench"), db.commit()),
        }
        for name, fn in cases.items():
            if a.only and name not in a.only:
                continue
            if name == "snapshot_create":
                r = timeit(fn, min(a.repeat, 2))
            else:
                r = timeit(fn, a.repeat)
            db.rollback()
            print(json.dumps({"label": a.label, "query": name, "ledger_entries": total,
                              "hot_account_entries": hot_n, **r}))
        return 0
    finally:
        db.close()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("generate")
    g.add_argument("--journals", type=int, default=250000)
    g.add_argument("--wallets", type=int, default=2000)
    g.add_argument("--i-know-this-is-disposable", action="store_true")
    q = sub.add_parser("queries")
    q.add_argument("--label", default="run")
    q.add_argument("--repeat", type=int, default=5)
    q.add_argument("--only", nargs="*")
    a = ap.parse_args(argv)
    return generate(a) if a.cmd == "generate" else queries(a)


if __name__ == "__main__":
    raise SystemExit(main())
