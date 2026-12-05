from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.database import get_db
from app.errors import not_found
from app.services.balance_service import get_normal_balance

router = APIRouter(tags=["Accounts"])


@router.get("/accounts/{account_id}/balance")
def account_balance(account_id: int, db: Session = Depends(get_db)):
    """Balance on the account's normal side, from POSTED ledger entries."""

    info = get_normal_balance(db, account_id)
    if info is None:
        raise not_found("ACCOUNT_NOT_FOUND",
                        f"Account {account_id} does not exist.",
                        {"account_id": account_id})

    account = info["account"]
    return {
        "account_id": account.id,
        "account_number": account.account_number,
        "currency": account.currency.strip(),
        "status": account.status,
        "account_type": info["account_type"],
        "normal_side": info["normal_side"],
        "total_debits": format(info["total_debits"], ".4f"),
        "total_credits": format(info["total_credits"], ".4f"),
        "balance": format(info["balance"], ".4f"),
    }
