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


def classify_failure(http_status: int) -> str:
    """REJECTED = refused by rule (HTTP 4xx); FAILED = anything else (5xx or an unexpected status).

    Deliberately conservative: only a genuine 4xx is REJECTED. Note that a transient 409 (for example
    "positions changed, retry") is still a 4xx and therefore REJECTED; the class describes the HTTP outcome.
    """
    return REJECTED if 400 <= int(http_status) <= 499 else FAILED


def lifecycle_state(journal_status: str, reversed_by_posted_reversal: bool) -> str:
    """State of an existing journal: REVERSED only when a POSTED REVERSAL journal references it."""
    if journal_status == "POSTED":
        return "REVERSED" if reversed_by_posted_reversal else "POSTED"
    return journal_status          # DRAFT is never visible outside the posting transaction
