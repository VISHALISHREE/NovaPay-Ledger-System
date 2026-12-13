from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session
from uuid import UUID

from src.database import get_db
from src.errors import not_found
from src.middleware.security import authorize_account, require_actor
from src.services.transactions.loans import loan_state, loan_summary

router = APIRouter(prefix="/loans", tags=["Loans"])


@router.get("/{loan_id}")
def get_loan(loan_id: str, db: Session = Depends(get_db), actor: str = Depends(require_actor)):
    """Loan account view derived from the ledger (spec B6 scenario 3): outstanding balance, EMI in force, remaining tenure,
    next EMI date, overdue installments. Borrower or administrative actor; everyone else gets the same 404 as for a missing loan."""
    try:
        parsed = UUID(loan_id)
    except ValueError:
        raise not_found("LOAN_NOT_FOUND", "Loan not found.")
    state = loan_state(db, parsed)
    if state is None:
        raise not_found("LOAN_NOT_FOUND", "Loan not found.")
    try:
        authorize_account(db, actor, state["customer_account_id"])
    except Exception:
        raise not_found("LOAN_NOT_FOUND", "Loan not found.")
    return loan_summary(db, parsed)
