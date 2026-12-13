from fastapi import APIRouter, Depends, Header, Query
from fastapi.responses import Response
from sqlalchemy.orm import Session

from src.database import get_db
from src.errors import ApiError, not_found, unauthenticated
from src.services import report_service
from src.services.balance_service import get_normal_balance
from src.middleware.security import authorize_account, require_actor
from src.utils.dates import parse_bound

router = APIRouter(tags=["Accounts"])


@router.get("/accounts/{account_id}/balance")
def account_balance(account_id: int, db: Session = Depends(get_db),
                    actor: str = Depends(require_actor)):
    """Balance on the account's normal side, from POSTED ledger entries.
    Owner or administrative actor only."""

    authorize_account(db, actor, account_id)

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


def _authorise_statement(db, account_id, x_user_id):
    """Owner of the account, or an administrative actor. System accounts are
    administrative only. Shared policy: app.security.authorize_account."""

    if not x_user_id or not x_user_id.strip():
        raise unauthenticated("X-User-Id header is required.")
    authorize_account(db, x_user_id, account_id)


def _range(start_date, end_date):
    start = parse_bound(start_date, "start_date", end_of_day=False)
    end = parse_bound(end_date, "end_date", end_of_day=True)
    if start and end and start > end:
        raise ApiError(422, "VALIDATION_ERROR", "TXN_4220",
                       "start_date must not be after end_date.",
                       {"start_date": start_date, "end_date": end_date})
    return start, end


@router.get("/accounts/{account_id}/statement")
def account_statement(
    account_id: int,
    start_date: str | None = Query(default=None, description="ISO date/datetime (effective_date >=)"),
    end_date: str | None = Query(default=None, description="ISO date (inclusive) or datetime"),
    from_: str | None = Query(default=None, alias="from", description="Alias of start_date (specification name)."),
    to: str | None = Query(default=None, description="Alias of end_date (specification name)."),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=200),
    x_user_id: str | None = Header(default=None),
    db: Session = Depends(get_db),
):
    """Statement with opening/closing balance and a running balance that
    continues across pages. Ordered by (effective_date, chain_position)."""

    _authorise_statement(db, account_id, x_user_id)
    start, end = _range(start_date or from_, end_date or to)
    return report_service.account_statement(db, account_id, start, end, page, page_size)


@router.get("/accounts/{account_id}/statement.csv")
def account_statement_csv(
    account_id: int,
    start_date: str | None = Query(default=None),
    end_date: str | None = Query(default=None),
    from_: str | None = Query(default=None, alias="from"),
    to: str | None = Query(default=None),
    x_user_id: str | None = Header(default=None),
    db: Session = Depends(get_db),
):
    """The whole date range as CSV (amounts keep four decimals)."""

    _authorise_statement(db, account_id, x_user_id)
    start, end = _range(start_date or from_, end_date or to)
    body = report_service.statement_csv(db, account_id, start, end)
    return Response(
        content=body, media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition":
                 f'attachment; filename="statement-{account_id}.csv"'})


@router.get("/accounts/{account_id}/balance-history")
def balance_history(
    account_id: int,
    as_of_date: str = Query(description="ISO date (end of that UTC day) or datetime"),
    x_user_id: str | None = Header(default=None),
    db: Session = Depends(get_db),
):
    """Historical balance at a point in time, computed from the ledger."""

    _authorise_statement(db, account_id, x_user_id)
    as_of = parse_bound(as_of_date, "as_of_date", end_of_day=True)
    return report_service.balance_as_of(db, account_id, as_of)
