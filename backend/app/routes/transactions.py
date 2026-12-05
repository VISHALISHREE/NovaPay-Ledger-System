from fastapi import APIRouter, Body, Depends, Header, Request, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database import get_db
from app.errors import not_found, unauthenticated
from app.models.ledger import JournalTransaction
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
def get_transaction(journal_id: str, db: Session = Depends(get_db)):
    from uuid import UUID

    try:
        parsed = UUID(journal_id)
    except ValueError:
        raise not_found("TRANSACTION_NOT_FOUND", "Transaction not found.")

    exists = db.execute(
        select(JournalTransaction.journal_id).where(
            JournalTransaction.journal_id == parsed)
    ).scalar_one_or_none()
    if exists is None:
        raise not_found("TRANSACTION_NOT_FOUND", "Transaction not found.")
    return render_journal(db, parsed)


@router.get("/transaction-types")
def list_transaction_types():
    return [
        {"number": h.type_number, "transaction_type": h.transaction_type,
         "title": h.title,
         "payload_schema": h.payload_model.model_json_schema()}
        for h in sorted(REGISTRY.values(), key=lambda h: h.type_number)
    ]
