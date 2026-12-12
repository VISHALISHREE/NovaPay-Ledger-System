"""Transaction lifecycle vocabulary (spec A4.1) and failure classification (ADR-008).

Pure functions, no database access, so the rules can be tested exhaustively.

Persisted lifecycle (see ADR-008): PROCESSING lives on idempotency_keys.status, POSTED on
journal_transactions.status, FAILED/REJECTED on idempotency_keys.failure_class, and REVERSED is DERIVED
from a POSTED REVERSAL journal (never written onto the original). INITIATED and REVERSAL_PENDING have no
persisted representation (REVERSAL_PENDING is not applicable: reversals post immediately).
"""

REJECTED = "REJECTED"
FAILED = "FAILED"
FAILURE_CLASSES = (REJECTED, FAILED)


def classify_failure(http_status: int, retryable: bool = False) -> str:
    """REJECTED = the system refused a request by rule (HTTP 4xx, not retryable).
    FAILED = it could not complete a valid request: 5xx, an unexpected status, or a TRANSIENT 4xx (a
    retryable conflict such as "positions changed, retry"). Retryability is stored separately
    (idempotency_keys.failure_retryable); it never changes the HTTP response.
    """
    if retryable:
        return FAILED
    return REJECTED if 400 <= int(http_status) <= 499 else FAILED


def lifecycle_state(journal_status: str, reversed_by_posted_reversal: bool) -> str:
    """State of an existing journal: REVERSED only when a POSTED REVERSAL journal references it."""
    if journal_status == "POSTED":
        return "REVERSED" if reversed_by_posted_reversal else "POSTED"
    return journal_status          # DRAFT is never visible outside the posting transaction


# ---------------------------------------------------------------------------------------------------------------
# Persisted lifecycle (spec A4.1). The same transition table is enforced in the database (migration 029 CHECK).
# ---------------------------------------------------------------------------------------------------------------
STATES = ("INITIATED", "PROCESSING", "POSTED", "FAILED", "REJECTED", "REVERSAL_PENDING", "REVERSED")
TERMINAL_STATES = ("FAILED", "REJECTED", "REVERSED")
ALLOWED_TRANSITIONS = {
    None: ("INITIATED",),
    "INITIATED": ("PROCESSING", "REJECTED"),
    "PROCESSING": ("POSTED", "FAILED"),
    "POSTED": ("REVERSAL_PENDING",),
    "REVERSAL_PENDING": ("REVERSED",),
    "FAILED": (),
    "REJECTED": (),
    "REVERSED": (),
}


def can_transition(from_state, to_state) -> bool:
    return to_state in ALLOWED_TRANSITIONS.get(from_state, ())


def is_immutable(state: str) -> bool:
    """A4.1 "Immutable?" column: INITIATED and PROCESSING can still change; every later state is fixed."""
    return state not in ("INITIATED", "PROCESSING")


def record_sequence(db, user_id, idempotency_key, transaction_type, journal_id, steps):
    """Append an ordered list of (state, occurred_at[, detail]) steps as lifecycle events in the CALLER's transaction.
    The first step starts the sequence (from_state NULL); each later step follows from the previous one."""
    from sqlalchemy import text
    previous = None
    for step in steps:
        state, at = step[0], step[1]
        detail = step[2] if len(step) > 2 else None
        if not can_transition(previous, state):
            raise ValueError(f"illegal lifecycle transition {previous} -> {state}")
        db.execute(text("""
            INSERT INTO transaction_lifecycle_events (journal_id, user_id, idempotency_key, transaction_type,
                                                      from_state, to_state, detail, occurred_at)
            VALUES (:j, :u, :k, :t, :f, :s, :d, :at)"""),
                   {"j": journal_id, "u": user_id, "k": idempotency_key, "t": transaction_type, "f": previous,
                    "s": state, "d": (detail or None) and detail[:500], "at": at})
        previous = state


def record_rejected(user_id, idempotency_key, transaction_type, detail):
    """Best-effort INITIATED -> REJECTED for a request refused at validation (bad schema, duplicate key with another
    body). Uses its own session so it persists even though no idempotency row is written; never raises."""
    from datetime import datetime, timedelta, timezone
    try:
        from app.database import SessionLocal
        db = SessionLocal()
        try:
            now = datetime.now(timezone.utc)
            record_sequence(db, user_id, idempotency_key, transaction_type or "UNKNOWN", None,
                            [("INITIATED", now), ("REJECTED", now + timedelta(microseconds=1), detail)])
            db.commit()
        finally:
            db.close()
    except Exception:             # noqa: BLE001 - logging the lifecycle must never break a response
        pass
