from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.database import get_db
from app.services.trial_balance_service import (
    generate_trial_balance, parse_as_of, reconcile_snapshots,
)

router = APIRouter(tags=["Reports"])


@router.get("/trial-balance")
def trial_balance(
    as_of_date: str | None = Query(
        default=None,
        description="ISO date (end of that UTC day) or datetime. "
                    "Omit for the current state (read from balance snapshots)."),
    db: Session = Depends(get_db),
):
    """Trial balance by Chart-of-Accounts code and currency."""
    return generate_trial_balance(db, parse_as_of(as_of_date))


@router.get("/trial-balance/reconciliation")
def trial_balance_reconciliation(db: Session = Depends(get_db)):
    """Verify the snapshot cache against the ledger and that debits = credits."""
    return reconcile_snapshots(db)
