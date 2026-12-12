#!/usr/bin/env python
"""Speed Demon measurement (spec B5): transaction latency at 100 concurrent users, against a REAL uvicorn server.

    python scripts/load_100_users.py [--users 100] [--seconds 20] [--port 18010] [--json out.json]

Starts `uvicorn app.main:app` as a subprocess against DATABASE_URL (use a disposable test database), creates one funded wallet pair per
simulated user, then every user posts transactions back-to-back (P2P transfers, 1 in 5 a balance read) for the duration. Reports
throughput and latency p50 / p95 / p99 for POST /transactions and compares p99 with the badge threshold (100 ms). Exit code 0 always:
this is a measurement, not a test; the numbers are written to docs/performance.md by hand.
"""

import argparse
import json
import os
import statistics
import subprocess
import sys
import threading
import time
import uuid

import httpx

from pathlib import Path

from _cli_common import ROOT as _ROOT, require_database_url

ROOT = Path(_ROOT)


def pct(sorted_values, q):
    return sorted_values[min(len(sorted_values) - 1, int(q * len(sorted_values)))] if sorted_values else None


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--users", type=int, default=100)
    p.add_argument("--seconds", type=int, default=20)
    p.add_argument("--port", type=int, default=18010)
    p.add_argument("--json")
    a = p.parse_args()
    require_database_url()
    env = {**os.environ, "NOVAPAY_RATE_LIMIT_PER_MINUTE": "0", "PYTHONPATH": str(ROOT / "backend")}
    server = subprocess.Popen([sys.executable, "-m", "uvicorn", "app.main:app", "--port", str(a.port), "--log-level", "warning"],
                              cwd=str(ROOT / "backend"), env=env)
    base = f"http://127.0.0.1:{a.port}/api/v1"
    try:
        for _ in range(60):
            try:
                if httpx.get(f"{base}/health", timeout=2).status_code == 200:
                    break
            except Exception:
                time.sleep(0.5)
        admin = {"X-User-Id": "ADMIN:load"}
        wallets = []
        with httpx.Client(timeout=30) as c:
            for i in range(a.users):
                owner = f"LOAD_{uuid.uuid4().hex[:10]}"
                ids = []
                for _ in range(2):
                    sys.path.insert(0, str(ROOT / "backend"))
                    from sqlalchemy import text
                    from app.database import SessionLocal
                    db = SessionLocal()
                    try:
                        cat = db.execute(text("SELECT id FROM account_catalog WHERE account_code='1001'")).scalar_one()
                        ids.append(db.execute(text("INSERT INTO financial_accounts (account_number, catalog_id, owner_reference, currency, status) "
                                                   "VALUES (:n, :c, :o, 'INR', 'ACTIVE') RETURNING id"),
                                              {"n": f"LOAD-{uuid.uuid4().hex[:12]}", "c": cat, "o": owner}).scalar_one())
                        db.commit()
                    finally:
                        db.close()
                r = c.post(f"{base}/transactions", headers={**admin, "X-Idempotency-Key": uuid.uuid4().hex},
                           json={"transaction_type": "CUSTOMER_DEPOSIT", "payload": {"account_id": ids[0], "amount": "100000.00", "currency": "INR",
                                                                                     "kyc_verified": True, "aml_screening": "CLEAR"}})
                assert r.status_code == 201, r.text
                wallets.append((owner, ids[0], ids[1]))
        lat, errors, stop = [], [], time.time() + a.seconds
        lock = threading.Lock()

        def user(owner, src, dst):
            with httpx.Client(timeout=60) as c:
                while time.time() < stop:
                    t0 = time.perf_counter()
                    r = c.post(f"{base}/transactions", headers={"X-User-Id": owner, "X-Idempotency-Key": uuid.uuid4().hex},
                               json={"transaction_type": "P2P_TRANSFER", "payload": {"sender_account_id": src, "recipient_account_id": dst,
                                                                                      "amount": "1.00", "currency": "INR"}})
                    ms = (time.perf_counter() - t0) * 1000
                    with lock:
                        (lat if r.status_code == 201 else errors).append(ms if r.status_code == 201 else r.status_code)

        started = time.time()
        threads = [threading.Thread(target=user, args=w) for w in wallets]
        [t.start() for t in threads]
        [t.join() for t in threads]
        elapsed = time.time() - started
        lat.sort()
        out = {"users": a.users, "seconds": round(elapsed, 1), "posted": len(lat), "errors": len(errors), "throughput_per_s": round(len(lat) / elapsed, 1),
               "latency_ms": {"p50": round(pct(lat, .5), 1), "p95": round(pct(lat, .95), 1), "p99": round(pct(lat, .99), 1),
                              "mean": round(statistics.mean(lat), 1), "max": round(max(lat), 1)} if lat else None,
               "badge_threshold_p99_ms": 100, "speed_demon_met": bool(lat) and pct(lat, .99) < 100}
        print(json.dumps(out, indent=2))
        if a.json:
            open(a.json, "w", encoding="utf8").write(json.dumps(out, indent=2))
    finally:
        server.terminate()
        try:
            server.wait(10)
        except Exception:
            server.kill()


if __name__ == "__main__":
    main()
