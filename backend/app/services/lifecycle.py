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
