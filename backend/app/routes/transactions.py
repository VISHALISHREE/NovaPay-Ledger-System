from fastapi import APIRouter, Body, Depends, Header, Request, Response
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.database import get_db
from app.errors import not_found, unauthenticated
from app.security import authorize_journal, require_actor
from app.services.transaction_executor import process_transaction, render_journal
from app.services.transactions import REGISTRY

router = APIRouter(tags=["Transactions"])


@router.post("/transactions", status_code=201)
def create_transaction(
    response: Response,
    body: dict = Body(...),
    x_user_id: str | None = Header(default=None),
    x_idempotency_key: str | None = Header(default=None),
):
    """Post a transaction. Requires X-User-Id and X-Idempotency-Key headers.

    Body: {"transaction_type": "...", "payload": {...}}. A retry with the same
    key and body returns the original result (HTTP 200, header
    `Idempotent-Replayed: true`); the same key with a different body is 409.
    """

    if not x_user_id:
        raise unauthenticated("X-User-Id header is required.")

    result = process_transaction(x_user_id, x_idempotency_key or "", body)

    response.status_code = result.status_code
    if result.replayed:
        response.headers["Idempotent-Replayed"] = "true"
    return result.body


@router.post("/transactions/{journal_id}/reversal", status_code=201)
def reverse_transaction_api(
    journal_id: str,
    response: Response,
    body: dict = Body(...),
    x_user_id: str | None = Header(default=None),
    x_idempotency_key: str | None = Header(default=None),
):
    """Reverse a POSTED transaction with an exact mirror journal.

    Body: {"reason": "..."}. Administrative actors only. Same idempotency
    semantics as POST /transactions.
    """

    if not x_user_id:
        raise unauthenticated("X-User-Id header is required.")
    result = process_transaction(
        x_user_id, x_idempotency_key or "",
        {"transaction_type": "REVERSAL",
         "payload": {"original_journal_id": journal_id,
                     "reason": body.get("reason", "")}})
    response.status_code = result.status_code
    if result.replayed:
        response.headers["Idempotent-Replayed"] = "true"
    return result.body


@router.get("/transactions/{journal_id}")
def get_transaction(journal_id: str, db: Session = Depends(get_db),
                    actor: str = Depends(require_actor)):
    """Participant (poster or owner of a customer account on the journal) or administrative actor.
    Everyone else gets the same 404 as for a journal that does not exist."""

    parsed = authorize_journal(db, actor, journal_id)
    return render_journal(db, parsed)


@router.get("/transactions/{journal_id}/lifecycle")
def transaction_lifecycle(journal_id: str, db: Session = Depends(get_db), actor: str = Depends(require_actor)):
    """Persisted lifecycle history of a transaction (spec A4.1): INITIATED -> PROCESSING -> POSTED | FAILED, and
    POSTED -> REVERSAL_PENDING -> REVERSED. Same visibility rules as GET /transactions/{id}."""
    parsed = authorize_journal(db, actor, journal_id)
    rows = db.execute(text("""
        SELECT from_state, to_state, detail, occurred_at, idempotency_key
        FROM transaction_lifecycle_events WHERE journal_id = :j ORDER BY occurred_at, event_id"""), {"j": parsed}).all()
    return {"journal_id": str(parsed),
            "current_state": render_journal(db, parsed)["lifecycle_state"],
            "events": [{"from": r[0], "to": r[1], "detail": r[2], "at": r[3].isoformat()} for r in rows]}


@router.get("/transaction-types")
def list_transaction_types(actor: str = Depends(require_actor)):
    """Registry + payload schemas. Not sensitive, but requires an authenticated actor (no anonymous API mapping)."""
    return [
        {"number": h.type_number, "transaction_type": h.transaction_type,
         "title": h.title,
         "payload_schema": h.payload_model.model_json_schema()}
        for h in sorted(REGISTRY.values(), key=lambda h: h.type_number)
    ]
