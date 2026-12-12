"""Background operational jobs that must run every few seconds/minutes (so they are not daily scheduler jobs):

  * cleanup_stale_processing - spec A9.3: "background cleanup job that marks stale PROCESSING keys (older than 5
    minutes) as FAILED, allowing retry".
  * run_cycle                - one worker pass: cleanup + payment retry queue + (optional) hash-chain quarantine scan.

On a healthy system the cleanup finds nothing: this code never commits a PROCESSING row (ADR-005/ADR-008 - the row lives
in the request's open transaction, so a crash rolls it back). The job still exists because the specification requires it
and because a row can be PROCESSING and committed through a legacy or manual path; it is the safety net, and it is
exercised by tests that create such a row on purpose.
"""

import logging
from datetime import datetime, timezone

from sqlalchemy import text

from app import config
from app.errors import ApiError, error_body

logger = logging.getLogger("novapay.ops_jobs")


def cleanup_stale_processing(db, older_than_seconds=None):
    """Mark committed PROCESSING keys untouched for `older_than_seconds` (default 5 min) as FAILED (retryable).
    Returns the list of affected (user_id, idempotency_key). Safe to run concurrently (row-level UPDATE)."""
    secs = config.STALE_PROCESSING_SECONDS if older_than_seconds is None else older_than_seconds
    err = ApiError(503, "SERVICE_UNAVAILABLE", "TXN_5032",
                   "The original attempt was abandoned (processing did not finish). Retry with the same idempotency key.",
                   {"reason": "STALE_PROCESSING", "stale_after_seconds": secs}, retryable=True)
    body = error_body(err, "cleanup-job")
    rows = db.execute(text("""
        UPDATE idempotency_keys
           SET status = 'FAILED', response_status = 503, response_body = CAST(:b AS jsonb),
               failure_class = 'FAILED', failure_retryable = TRUE, failure_class_backfilled = FALSE, updated_at = now()
         WHERE status = 'PROCESSING' AND updated_at < now() - make_interval(secs => :s)
         RETURNING user_id, idempotency_key"""), {"b": __import__("json").dumps(body), "s": secs}).all()
    db.commit()
    for user_id, key in rows:
        logger.warning('{"event": "stale_processing_key_failed", "user_id": "%s", "idempotency_key": "%s"}', user_id, key)
    return [(r[0], r[1]) for r in rows]


_last_liquidity_check = 0.0


def liquidity_tick(force: bool = False):
    """Evaluate the liquidity early-warning thresholds at most every LIQUIDITY_CHECK_SECONDS (Part C case study 5)."""
    import time
    from app import config
    from app.database import SessionLocal
    from app.services import liquidity_service
    global _last_liquidity_check
    now = time.monotonic()
    if not force and now - _last_liquidity_check < config.LIQUIDITY_CHECK_SECONDS:
        return None
    _last_liquidity_check = now
    db = SessionLocal()
    try:
        r = liquidity_service.check_early_warning(db)
        return {"status": r["status"], "findings": len(r["findings"])}
    finally:
        db.close()


def run_cycle(retry_limit=20):
    """One pass of every background job. Returns a summary dict (also what the worker logs)."""
    from app.database import SessionLocal
    from app.services import retry_queue

    summary = {"at": datetime.now(timezone.utc).isoformat()}
    db = SessionLocal()
    try:
        summary["stale_processing_failed"] = len(cleanup_stale_processing(db))
    finally:
        db.close()
    summary["retry_queue"] = retry_queue.process_due(limit=retry_limit)
    from app.services import fx_realised
    summary["fx_realised_backfilled"] = fx_realised.backfill_missing()
    summary["liquidity"] = liquidity_tick()
    return summary
