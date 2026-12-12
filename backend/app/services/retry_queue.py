"""Payment retry queue and dead-letter queue (spec A10.5: "queue the transaction for retry rather than rejecting it;
dead-letter queue for transactions that fail after maximum retries").

Flow
  1. A queueable transaction (type 2 card deposit; type 6 online merchant payment, which also call the payment
     gateway) hits a gateway that is down or whose circuit is open. The executor stores the request in
     `payment_retry_queue` (status QUEUED, next_attempt_at = now + backoff) and answers HTTP 202 with the queue id.
     Nothing is posted to the ledger. The client's own retry with the same idempotency key gets the same 202.
  2. `process_due()` (run by the scheduler job `payment_retry`, or `POST /admin/queues/run`) re-executes each due
     request through the NORMAL transaction pipeline with the SAME idempotency key and body, so posting stays
     exactly-once and every validation, lock and hash-chain rule applies unchanged.
  3. Success -> COMPLETED (journal id recorded). Gateway still unavailable -> attempts + 1 and exponential backoff.
     After `max_attempts` (or a definitive business rejection) -> DEAD: a `dead_letter_queue` row is written and a
     CRITICAL ops alert raised. An operator can requeue or discard a dead letter.
"""

import json
import logging
from datetime import datetime, timedelta, timezone
from uuid import UUID

from sqlalchemy import text

from app import config
from app.errors import ApiError, bad_request, not_found

logger = logging.getLogger("novapay.retry_queue")


def _now():
    return datetime.now(timezone.utc)


def find_active(db, user_id, key):
    return db.execute(text("""
        SELECT queue_id, request_hash, status, attempts, max_attempts, next_attempt_at, dependency
        FROM payment_retry_queue WHERE user_id = :u AND idempotency_key = :k AND status IN ('QUEUED', 'PROCESSING')"""),
        {"u": user_id, "k": key}).mappings().first()


def queued_body(row):
    return {"status": "QUEUED", "queue_id": str(row["queue_id"]), "dependency": row["dependency"],
            "attempts": row["attempts"], "max_attempts": row["max_attempts"],
            "next_attempt_at": row["next_attempt_at"].isoformat(),
            "message": "The payment dependency is unavailable; the transaction was queued and will be retried. "
                       "Repeat the request with the same X-Idempotency-Key to check its state."}


def enqueue(db, user_id, key, request_hash, body, dependency, error):
    """Insert the queue row in the CALLER's transaction (the executor commits it together with the idempotency row)."""
    nxt = _now() + timedelta(seconds=config.GATEWAY_RETRY_BACKOFF_SECONDS)
    row = db.execute(text("""
        INSERT INTO payment_retry_queue (user_id, idempotency_key, request_hash, transaction_type, request_body,
                                         dependency, max_attempts, next_attempt_at, last_error)
        VALUES (:u, :k, :h, :t, CAST(:b AS jsonb), :d, :m, :n, :e)
        RETURNING queue_id, request_hash, status, attempts, max_attempts, next_attempt_at, dependency"""),
        {"u": user_id, "k": key, "h": request_hash, "t": body.get("transaction_type", ""),
         "b": json.dumps(body, default=str), "d": dependency, "m": config.GATEWAY_RETRY_MAX_ATTEMPTS, "n": nxt,
         "e": str(error)[:500]}).mappings().first()
    return dict(row)


def _dead_letter(db, row, reason):
    db.execute(text("""
        INSERT INTO dead_letter_queue (queue_id, user_id, idempotency_key, transaction_type, request_body, dependency,
                                       attempts, last_error)
        SELECT queue_id, user_id, idempotency_key, transaction_type, request_body, dependency, attempts, :r
        FROM payment_retry_queue WHERE queue_id = :q"""), {"r": reason[:500], "q": row["queue_id"]})
    db.execute(text("UPDATE payment_retry_queue SET status = 'DEAD', last_error = :r, updated_at = now() "
                    "WHERE queue_id = :q"), {"r": reason[:500], "q": row["queue_id"]})


def process_due(limit=20, now=None):
    """Retry every due queued transaction once. Returns a summary dict. Safe to run concurrently (SKIP LOCKED)."""
    from app.database import SessionLocal
    from app.services import ops_service
    from app.services.transaction_executor import process_transaction
    from app.integrations import DependencyUnavailable  # noqa: F401  (documented behaviour: surfaced as ApiError 503)

    now = now or _now()
    summary = {"examined": 0, "completed": 0, "requeued": 0, "dead": 0}
    db = SessionLocal()
    try:
        rows = db.execute(text("""
            SELECT queue_id, user_id, idempotency_key, request_body, attempts, max_attempts
            FROM payment_retry_queue WHERE status = 'QUEUED' AND next_attempt_at <= :n
            ORDER BY next_attempt_at LIMIT :l FOR UPDATE SKIP LOCKED"""), {"n": now, "l": limit}).mappings().all()
        claimed = [dict(r) for r in rows]
        for r in claimed:
            db.execute(text("UPDATE payment_retry_queue SET status = 'PROCESSING', updated_at = now() "
                            "WHERE queue_id = :q"), {"q": r["queue_id"]})
        db.commit()
    finally:
        db.close()

    for r in claimed:
        summary["examined"] += 1
        outcome, detail = _attempt(process_transaction, r)
        db = SessionLocal()
        try:
            attempts = r["attempts"] + 1
            if outcome == "ok":
                db.execute(text("""UPDATE payment_retry_queue SET status = 'COMPLETED', attempts = :a, journal_id = :j,
                                   last_error = NULL, completed_at = now(), updated_at = now() WHERE queue_id = :q"""),
                           {"a": attempts, "j": detail, "q": r["queue_id"]})
                summary["completed"] += 1
            elif outcome == "unavailable" and attempts < r["max_attempts"]:
                delay = config.GATEWAY_RETRY_BACKOFF_SECONDS * (2 ** (attempts - 1))
                db.execute(text("""UPDATE payment_retry_queue SET status = 'QUEUED', attempts = :a, last_error = :e,
                                   next_attempt_at = :n, updated_at = now() WHERE queue_id = :q"""),
                           {"a": attempts, "e": detail[:500], "n": now + timedelta(seconds=delay), "q": r["queue_id"]})
                summary["requeued"] += 1
            else:
                reason = (f"gave up after {attempts} attempts: {detail}" if outcome == "unavailable"
                          else f"rejected: {detail}")
                db.execute(text("UPDATE payment_retry_queue SET attempts = :a WHERE queue_id = :q"),
                           {"a": attempts, "q": r["queue_id"]})
                _dead_letter(db, {"queue_id": r["queue_id"]}, reason)
                summary["dead"] += 1
                db.commit()
                ops_service.raise_alert(
                    db, "CRITICAL", "DEAD_LETTER",
                    f"Queued payment {r['idempotency_key']} for {r['user_id']} moved to the dead-letter queue: {reason}",
                    {"queue_id": str(r["queue_id"]), "user_id": r["user_id"], "idempotency_key": r["idempotency_key"]},
                    dedupe_key=f"dlq:{r['queue_id']}")
                continue
            db.commit()
        finally:
            db.close()
    return summary


def _attempt(process_transaction, r):
    """-> ("ok", journal_id) | ("unavailable", msg) | ("rejected", msg)"""
    try:
        res = process_transaction(r["user_id"], r["idempotency_key"], r["request_body"], from_queue=True)
        return "ok", res.body.get("journal_id")
    except ApiError as exc:
        if exc.status == 503:
            return "unavailable", exc.message
        return "rejected", f"{exc.error_type} {exc.code}: {exc.message}"
    except Exception as exc:                                   # noqa: BLE001 - unexpected: keep it retryable once more
        logger.exception("retry-queue attempt crashed")
        return "unavailable", f"unexpected error: {type(exc).__name__}"


def list_queue(db, status=None, limit=100):
    rows = db.execute(text("""
        SELECT queue_id, user_id, idempotency_key, transaction_type, dependency, status, attempts, max_attempts,
               next_attempt_at, last_error, journal_id, created_at
        FROM payment_retry_queue WHERE (CAST(:s AS text) IS NULL OR status = :s) ORDER BY created_at DESC LIMIT :n"""),
        {"s": status, "n": limit}).mappings().all()
    return [{k: (str(v) if k in ("queue_id", "journal_id") and v is not None
                 else v.isoformat() if hasattr(v, "isoformat") else v) for k, v in dict(r).items()} for r in rows]


def list_dead_letters(db, status="DEAD", limit=100):
    rows = db.execute(text("""
        SELECT dlq_id, queue_id, user_id, idempotency_key, transaction_type, dependency, attempts, last_error, status,
               dead_at, resolved_by, resolved_at, resolution_note
        FROM dead_letter_queue WHERE (CAST(:s AS text) IS NULL OR status = :s) ORDER BY dead_at DESC LIMIT :n"""),
        {"s": status, "n": limit}).mappings().all()
    return [{k: (str(v) if k in ("dlq_id", "queue_id") else v.isoformat() if hasattr(v, "isoformat") else v)
             for k, v in dict(r).items()} for r in rows]


def resolve_dead_letter(db, dlq_id, action, actor, note=None):
    """action: 'requeue' (a fresh queue entry with reset attempts) or 'discard'."""
    try:
        dlq_id = UUID(str(dlq_id))
    except ValueError:
        raise not_found("DEAD_LETTER_NOT_FOUND", "Dead letter not found.")
    row = db.execute(text("SELECT * FROM dead_letter_queue WHERE dlq_id = :d FOR UPDATE"), {"d": dlq_id}).mappings().first()
    if row is None:
        raise not_found("DEAD_LETTER_NOT_FOUND", "Dead letter not found.")
    if row["status"] != "DEAD":
        raise bad_request(f"Dead letter is already {row['status']}.")
    if action == "discard":
        db.execute(text("""UPDATE dead_letter_queue SET status = 'DISCARDED', resolved_by = :a, resolved_at = now(),
                           resolution_note = :n WHERE dlq_id = :d"""), {"a": actor, "n": note, "d": dlq_id})
        db.commit()
        return {"dlq_id": str(dlq_id), "status": "DISCARDED"}
    if action != "requeue":
        raise bad_request("action must be 'requeue' or 'discard'.")
    # the original queue row is terminal (DEAD); a requeue creates a new entry for the same request
    import hashlib  # noqa: F401
    old = db.execute(text("SELECT request_hash FROM payment_retry_queue WHERE queue_id = :q"),
                     {"q": row["queue_id"]}).scalar_one()
    new = db.execute(text("""
        INSERT INTO payment_retry_queue (user_id, idempotency_key, request_hash, transaction_type, request_body,
                                         dependency, max_attempts, next_attempt_at, last_error)
        VALUES (:u, :k, :h, :t, CAST(:b AS jsonb), :d, :m, now(), :e) RETURNING queue_id"""),
        {"u": row["user_id"], "k": row["idempotency_key"], "h": old, "t": row["transaction_type"],
         "b": json.dumps(row["request_body"], default=str), "d": row["dependency"],
         "m": config.GATEWAY_RETRY_MAX_ATTEMPTS, "e": f"requeued by {actor}"}).scalar_one()
    db.execute(text("""UPDATE dead_letter_queue SET status = 'REQUEUED', resolved_by = :a, resolved_at = now(),
                       resolution_note = :n WHERE dlq_id = :d"""), {"a": actor, "n": note, "d": dlq_id})
    db.commit()
    return {"dlq_id": str(dlq_id), "status": "REQUEUED", "queue_id": str(new)}
