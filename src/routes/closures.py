from fastapi import APIRouter, Body, Depends
from sqlalchemy.orm import Session

from src.database import get_db
from src.errors import bad_request, forbidden, not_found
from src.middleware.security import require_actor, require_admin
from src.services import closure_service
from src.services.transactions.common import is_privileged

router = APIRouter(tags=["Account closure"])


def _own_or_admin(db, actor, closure_id):
    c = closure_service._closure_row(db, closure_id)
    if not is_privileged(actor) and c["owner_reference"] != actor:
        raise not_found("CLOSURE_NOT_FOUND", "Account closure not found.")
    return c


@router.post("/account-closures", status_code=201)
def start_closure(body: dict = Body(...), actor: str = Depends(require_actor), db: Session = Depends(get_db)):
    """Start closing a customer: all their wallets become CLOSING. Body: {"bank_reference", "final_statement_acknowledged": true,
    "owner_reference"? (administrative actors only; customers close themselves)}."""
    owner = body.get("owner_reference") or actor
    if owner != actor and not is_privileged(actor):
        raise forbidden("You may only close your own accounts.")
    return closure_service.start_closure(db, owner, actor, body.get("bank_reference"), bool(body.get("final_statement_acknowledged")))


@router.post("/account-closures/{closure_id}/advance")
def advance(closure_id: str, actor: str = Depends(require_actor), db: Session = Depends(get_db)):
    """Run every closure step that can run now (waits while a merchant refund is pending). Idempotent and resumable."""
    _own_or_admin(db, actor, closure_id)
    return closure_service.advance_closure(closure_id, actor)


@router.get("/account-closures/{closure_id}")
def get_closure(closure_id: str, actor: str = Depends(require_actor), db: Session = Depends(get_db)):
    _own_or_admin(db, actor, closure_id)
    return closure_service.render_closure(db, closure_id)


@router.get("/account-closures/{closure_id}/statement")
def closure_statement(closure_id: str, actor: str = Depends(require_actor), db: Session = Depends(get_db)):
    """The final statement covering the entire lifetime of every wallet (regenerated from the immutable ledger)."""
    c = _own_or_admin(db, actor, closure_id)
    return closure_service.final_statement(db, c["owner_reference"])


@router.post("/account-closures/{closure_id}/cancel")
def cancel(closure_id: str, actor: str = Depends(require_admin), db: Session = Depends(get_db)):
    return closure_service.cancel_closure(db, closure_id, actor)


@router.post("/pending-refunds", status_code=201)
def create_pending_refund(body: dict = Body(...), actor: str = Depends(require_admin), db: Session = Depends(get_db)):
    """Record a merchant refund that has been initiated but has not settled (administrative actors only)."""
    for k in ("account_id", "original_journal_id", "amount"):
        if k not in body:
            raise bad_request(f"{k} is required.")
    return closure_service.create_pending_refund(db, actor, body["account_id"], body["original_journal_id"], body["amount"], body.get("reason"))


@router.get("/pending-refunds/{refund_id}")
def get_pending_refund(refund_id: str, actor: str = Depends(require_admin), db: Session = Depends(get_db)):
    return closure_service.get_pending_refund(db, refund_id)


@router.post("/pending-refunds/{refund_id}/settle")
def settle_pending_refund(refund_id: str, actor: str = Depends(require_admin)):
    return closure_service.settle_pending_refund(refund_id, actor)


@router.post("/pending-refunds/{refund_id}/cancel")
def cancel_pending_refund(refund_id: str, body: dict = Body(default={}), actor: str = Depends(require_admin), db: Session = Depends(get_db)):
    return closure_service.cancel_pending_refund(db, refund_id, actor, body.get("note"))
