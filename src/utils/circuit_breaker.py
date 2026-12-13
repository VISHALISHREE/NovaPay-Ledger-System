"""Circuit breaker for external dependencies (spec A10.4).

CLOSED   all calls pass; failures are counted in a rolling window.
OPEN     after `failure_threshold` failures in `window_seconds`, calls are
         rejected immediately with CircuitOpenError (-> HTTP 503 + Retry-After).
HALF_OPEN after `cooldown_seconds`, ONE trial call is allowed; success closes
         the circuit, failure re-opens it.
"""

import threading
import time
from collections import deque


class CircuitOpenError(Exception):
    def __init__(self, name, retry_after):
        super().__init__(f"Circuit '{name}' is open.")
        self.name = name
        self.retry_after = max(1, int(retry_after + 0.999))


class CircuitBreaker:
    def __init__(self, name, failure_threshold=5, window_seconds=60,
                 cooldown_seconds=30, clock=time.monotonic):
        self.name = name
        self.failure_threshold = failure_threshold
        self.window_seconds = window_seconds
        self.cooldown_seconds = cooldown_seconds
        self._clock = clock
        self._lock = threading.Lock()
        self._failures = deque()
        self._state = "CLOSED"
        self._opened_at = 0.0
        self._trial_in_flight = False

    @property
    def state(self):
        with self._lock:
            self._maybe_half_open()
            return self._state

    def _maybe_half_open(self):
        if (self._state == "OPEN"
                and self._clock() - self._opened_at >= self.cooldown_seconds):
            self._state = "HALF_OPEN"
            self._trial_in_flight = False

    def call(self, fn, *args, **kwargs):
        with self._lock:
            self._maybe_half_open()
            if self._state == "OPEN":
                raise CircuitOpenError(
                    self.name,
                    self.cooldown_seconds - (self._clock() - self._opened_at))
            if self._state == "HALF_OPEN":
                if self._trial_in_flight:
                    raise CircuitOpenError(self.name, 1)
                self._trial_in_flight = True

        try:
            result = fn(*args, **kwargs)
        except Exception:
            with self._lock:
                self._record_failure()
            raise
        with self._lock:
            if self._state == "HALF_OPEN":
                self._state = "CLOSED"
                self._failures.clear()
            self._trial_in_flight = False
        return result

    def _record_failure(self):
        now = self._clock()
        self._trial_in_flight = False
        if self._state == "HALF_OPEN":
            self._trip(now)
            return
        self._failures.append(now)
        while self._failures and now - self._failures[0] > self.window_seconds:
            self._failures.popleft()
        if len(self._failures) >= self.failure_threshold:
            self._trip(now)

    def _trip(self, now):
        self._state = "OPEN"
        self._opened_at = now
        self._failures.clear()
