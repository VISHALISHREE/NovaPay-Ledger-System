"""HTTP 429 rate limiting (spec A10.1 "Rate Limit 429 - Too many requests per second / minute").

A token bucket per client identity: `rate_per_minute` tokens refill continuously, `burst` is the bucket size.
Identity = the authenticated actor (X-User-Id; in jwt mode the auth middleware has already replaced it with the
verified subject) or, for unauthenticated calls, the client address. In-process state: each API worker has its own
buckets, so the effective limit is per worker; a gateway-level limiter remains recommended in front of the service.
Health checks are never limited.
"""

import threading
import time

from fastapi import Request
from fastapi.responses import JSONResponse

from src.errors import ApiError, error_body

EXEMPT_PATHS = ("/api/v1/health",)


class TokenBuckets:
    def __init__(self, rate_per_minute, burst, clock=time.monotonic, max_keys=100_000):
        self.rate = rate_per_minute / 60.0
        self.burst = float(burst)
        self._clock = clock
        self._lock = threading.Lock()
        self._buckets = {}
        self._max_keys = max_keys

    def take(self, key):
        """Return (allowed, retry_after_seconds)."""
        now = self._clock()
        with self._lock:
            tokens, last = self._buckets.get(key, (self.burst, now))
            tokens = min(self.burst, tokens + (now - last) * self.rate)
            if tokens >= 1.0:
                self._buckets[key] = (tokens - 1.0, now)
                allowed, retry = True, 0
            else:
                self._buckets[key] = (tokens, now)
                allowed, retry = False, max(1, int((1.0 - tokens) / self.rate + 0.999))
            if len(self._buckets) > self._max_keys:                 # bound memory: drop the oldest half
                for k in sorted(self._buckets, key=lambda x: self._buckets[x][1])[: self._max_keys // 2]:
                    self._buckets.pop(k, None)
            return allowed, retry


def identity(request: Request) -> str:
    actor = request.headers.get("x-user-id")
    if actor and actor.strip():
        return "u:" + actor.strip()[:100]
    return "ip:" + (request.client.host if request.client else "unknown")


def make_rate_limit_middleware(buckets: TokenBuckets):
    async def rate_limit_middleware(request: Request, call_next):
        if buckets is None or request.url.path in EXEMPT_PATHS:
            return await call_next(request)
        allowed, retry = buckets.take(identity(request))
        if allowed:
            return await call_next(request)
        err = ApiError(429, "RATE_LIMITED", "TXN_4290",
                       "Too many requests; back off and retry with exponential delay.",
                       {"retry_after_seconds": retry}, headers={"Retry-After": str(retry)}, retryable=True)
        rid = getattr(request.state, "request_id", "unknown")
        return JSONResponse(status_code=429, content=error_body(err, rid), headers=err.headers)
    return rate_limit_middleware
