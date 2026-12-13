from fastapi import APIRouter, Body, Depends
from sqlalchemy.orm import Session

from src.database import get_db
from src.middleware.security import require_admin
from src.services import balance_confirmations as svc

router = APIRouter(prefix="/confirmations", tags=["External confirmations"])


@router.post("", status_code=201)
def submit(body: dict = Body(...), actor: str = Depends(require_admin), db: Session = Depends(get_db)):
    """Record a custodian balance confirmation for a system account. Body: custodian, key_id, account_number, currency,
    confirmed_balance, as_of_date, signature (HMAC-SHA256 over the canonical message, with the custodian's pinned key).
    Forged/unverifiable confirmations are stored as REJECTED (and alert) rather than discarded. Never posts to the ledger."""
    return svc.submit(db, actor, body)


@router.get("/{confirmation_id}")
def get(confirmation_id: str, actor: str = Depends(require_admin), db: Session = Depends(get_db)):
    return svc.get(db, confirmation_id)


@router.post("/{confirmation_id}/reviews", status_code=201)
def review(confirmation_id: str, body: dict = Body(...), actor: str = Depends(require_admin),
           db: Session = Depends(get_db)):
    """Maker-checker decision {"decision": "APPROVE"|"REJECT", "note"?}. The submitter cannot review; a large balance needs
    two distinct approvers."""
    return svc.review(db, actor, confirmation_id, body.get("decision"), body.get("note"))
