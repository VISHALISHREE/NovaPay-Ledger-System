#!/usr/bin/env python3
"""Drive mixed read/write HTTP load while an operator event (e.g. an online migration) runs.

  python scripts/load_during_event.py --base http://127.0.0.1:8100 --duration 60 --event-at 20 \
      --event-cmd "python scripts/migrate.py up" --wallets 50 --hot-account 7

Reports requests, errors and latency percentiles for the phases before / during / after the event,
and the event's own duration and exit code. Stdlib only. Everything it prints is measured, not estimated.
"""
import argparse
import json
import random
import statistics
import subprocess
import threading
import time
import urllib.error
import urllib.request
import uuid


def call(base, method, path, user, body=None):
    data = json.dumps(body).encode() if body is not None else None
    h = {"X-User-Id": user, "Content-Type": "application/json", "X-Idempotency-Key": uuid.uuid4().hex}
    req = urllib.request.Request(base + path, data=data, method=method, headers=h)
    t = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            r.read()
            return r.status, (time.perf_counter() - t) * 1000
    except urllib.error.HTTPError as e:
        e.read()
        return e.code, (time.perf_counter() - t) * 1000
    except Exception:
        return 0, (time.perf_counter() - t) * 1000


def pct(xs, p):
    xs = sorted(xs)
    return round(xs[min(len(xs) - 1, int(len(xs) * p / 100))], 1) if xs else None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", required=True)
    ap.add_argument("--duration", type=int, default=60)
    ap.add_argument("--event-at", type=int, default=20)
    ap.add_argument("--event-cmd", required=True)
    ap.add_argument("--threads", type=int, default=6)
    ap.add_argument("--wallets", type=int, default=50, help="BENCH-W-n ids are discovered via --wallet-ids")
    ap.add_argument("--wallet-ids", required=True, help="comma list of 'id:owner' wallet pairs")
    ap.add_argument("--hot-account", type=int, required=True)
    a = ap.parse_args()
    wallets = [(int(x.split(":")[0]), x.split(":")[1]) for x in a.wallet_ids.split(",")]
    samples, lock = [], threading.Lock()
    t0 = time.perf_counter()
    stop = threading.Event()

    def worker(seed):
        rnd = random.Random(seed)
        while not stop.is_set():
            wid, owner = rnd.choice(wallets)
            r = rnd.random()
            if r < 0.4:
                op, (s, ms) = "write_deposit", call(a.base, "POST", "/api/v1/transactions", owner, {
                    "transaction_type": "CUSTOMER_DEPOSIT",
                    "payload": {"account_id": wid, "amount": "10.00", "currency": "INR",
                                "kyc_verified": True, "aml_screening": "CLEAR"}})
            elif r < 0.7:
                op, (s, ms) = "read_balance", call(a.base, "GET", f"/api/v1/accounts/{wid}/balance", owner)
            elif r < 0.9:
                op, (s, ms) = "read_wallet_statement", call(
                    a.base, "GET", f"/api/v1/accounts/{wid}/statement?page_size=50", owner)
            else:
                op, (s, ms) = "read_hot_statement", call(
                    a.base, "GET", f"/api/v1/accounts/{a.hot_account}/statement?page_size=50", "ADMIN-load")
            with lock:
                samples.append((time.perf_counter() - t0, op, s, ms))

    threads = [threading.Thread(target=worker, args=(i,), daemon=True) for i in range(a.threads)]
    for t in threads:
        t.start()
    time.sleep(a.event_at)
    ev_start = time.perf_counter() - t0
    p = subprocess.run(a.event_cmd, shell=True, capture_output=True, text=True)
    ev_end = time.perf_counter() - t0
    remaining = a.duration - ev_end
    if remaining > 0:
        time.sleep(remaining)
    stop.set()
    for t in threads:
        t.join(timeout=35)

    phases = {"before": (0, ev_start), "during": (ev_start, ev_end), "after": (ev_end, 1e9)}
    out = {"event": {"cmd": a.event_cmd, "seconds": round(ev_end - ev_start, 2), "exit": p.returncode,
                     "stdout_tail": p.stdout[-300:], "stderr_tail": p.stderr[-300:]}, "phases": {}}
    for name, (lo, hi) in phases.items():
        rows = [s for s in samples if lo <= s[0] < hi]
        errs = [s for s in rows if not (200 <= s[2] < 300)]
        by_status = {}
        for s in errs:
            by_status[s[2]] = by_status.get(s[2], 0) + 1
        lat = [s[3] for s in rows]
        out["phases"][name] = {"requests": len(rows), "errors": len(errs), "error_statuses": by_status,
                               "p50_ms": pct(lat, 50), "p95_ms": pct(lat, 95), "p99_ms": pct(lat, 99),
                               "max_ms": round(max(lat), 1) if lat else None}
    print(json.dumps(out, indent=2))


if __name__ == "__main__":
    main()
