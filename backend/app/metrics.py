"""In-process operational metrics (spec A10.3 "Metrics (Optional but Recommended)"): transaction processing latency (p50, p95, p99),
success/failure rate by transaction type, trial-balance discrepancy count and hash-chain verification status.

Counters and the latency samples live in this process (the last SAMPLE_LIMIT samples per type); with several API workers each has its
own view, so a metrics scraper should query every worker or the platform should ship the structured `novapay.transactions` log lines.
"""

import threading
from collections import deque

SAMPLE_LIMIT = 5000
_lock = threading.Lock()
_by_type: dict[str, dict] = {}


def record(transaction_type: str, status: str, duration_ms: float) -> None:
    with _lock:
        t = _by_type.setdefault(transaction_type, {"counts": {}, "samples": deque(maxlen=SAMPLE_LIMIT)})
        t["counts"][status] = t["counts"].get(status, 0) + 1
        t["samples"].append(duration_ms)


def reset() -> None:
    with _lock:
        _by_type.clear()


def percentile(sorted_samples, q: float):
    if not sorted_samples:
        return None
    # nearest-rank percentile
    rank = max(1, -(-int(q * len(sorted_samples) * 100) // 100))
    return sorted_samples[min(rank, len(sorted_samples)) - 1]


def snapshot() -> dict:
    with _lock:
        copy = {k: (dict(v["counts"]), sorted(v["samples"])) for k, v in _by_type.items()}
    types, all_samples, ok, bad = {}, [], 0, 0
    for name, (counts, samples) in sorted(copy.items()):
        success = counts.get("POSTED", 0) + counts.get("RECOVERED", 0)
        failure = counts.get("FAILED", 0) + counts.get("ERROR", 0) + counts.get("CONFLICT", 0)
        total = success + failure + counts.get("QUEUED", 0)
        ok, bad = ok + success, bad + failure
        all_samples += samples
        types[name] = {"counts": counts, "success_rate": round(success / total, 4) if total else None,
                       "latency_ms": {"p50": percentile(samples, 0.50), "p95": percentile(samples, 0.95),
                                      "p99": percentile(samples, 0.99), "samples": len(samples)}}
    all_samples.sort()
    return {"transactions": {"success": ok, "failure": bad,
                             "latency_ms": {"p50": percentile(all_samples, 0.50), "p95": percentile(all_samples, 0.95),
                                            "p99": percentile(all_samples, 0.99), "samples": len(all_samples)}},
            "by_type": types}
