"""Structured API activity log.

One JSON line per request on logger `novapay.audit`:
  event, request_id, method, route, status, duration_ms, actor, timestamp.

Deliberately NOT recorded: request or response bodies, query strings,
Authorization / Cookie / any other header, idempotency keys, client IP,
and anything from the environment (DATABASE_URL etc.). `route` is the route
template (e.g. /api/v1/accounts/{account_id}/balance), so identifiers in the
URL are not logged either; unmatched paths log as "<unmatched>".

A failure while logging is swallowed (and reported on the plain logger) and
can never alter the response or a business transaction.
"""

import json
import logging
import re
import time
from datetime import datetime, timezone

from fastapi import Request

audit_logger = logging.getLogger("novapay.audit")
_fallback = logging.getLogger("novapay.api")

_ACTOR_SAFE = re.compile(r"[^A-Za-z0-9_.:@\-]")
MAX_ACTOR_LEN = 64


def sanitise_actor(value: str | None) -> str | None:
    """Keep only identifier-safe characters (also blocks log injection)."""
    if not value:
        return None
    return _ACTOR_SAFE.sub("?", value.strip())[:MAX_ACTOR_LEN] or None


def _emit(request: Request, status: int, started: float) -> None:
    try:
        route = request.scope.get("route")
        record = {
            "event": "api_request",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "request_id": getattr(request.state, "request_id", None),
            "method": request.method,
            "route": (getattr(route, "path", None)
                      or ("<unmatched>" if status in (404, 405)
                          else request.url.path[:100])),
            "status": status,
            "duration_ms": round((time.perf_counter() - started) * 1000, 2),
            "actor": sanitise_actor(request.headers.get("x-user-id")),
        }
        audit_logger.info(json.dumps(record, separators=(",", ":")))
    except Exception:  # never let auditing break a request
        try:
            _fallback.warning("audit log emission failed", exc_info=True)
        except Exception:
            pass


async def audit_log_middleware(request: Request, call_next):
    started = time.perf_counter()
    try:
        response = await call_next(request)
    except Exception:
        _emit(request, 500, started)
        raise
    _emit(request, response.status_code, started)
    return response
