from fastapi import APIRouter, Depends, Query
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from src.database import get_db
from src.errors import ApiError
from src.middleware.security import require_admin
from fastapi import Body

from src.services import external_reconciliation, report_service, reversal_report, snapshot_service, upi_reconciliation
from src.utils.dates import parse_bound
from src.services.trial_balance_service import (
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
    actor: str = Depends(require_admin),
):
    """Trial balance by Chart-of-Accounts code and currency (institution-wide: admin only)."""
    return generate_trial_balance(db, parse_as_of(as_of_date))


@router.get("/trial-balance/reconciliation")
def trial_balance_reconciliation(db: Session = Depends(get_db),
                                 actor: str = Depends(require_admin)):
    """Verify the snapshot cache against the ledger and that debits = credits.
    READ-ONLY (admin only): nothing is written. To record the outcome use
    POST /trial-balance/reconciliation/runs."""
    result = reconcile_snapshots(db, record=False)
    db.rollback()                       # belt and braces: a GET never leaves anything behind
    return result


@router.post("/trial-balance/reconciliation/runs", status_code=201)
def record_reconciliation_run(db: Session = Depends(get_db),
                              actor: str = Depends(require_admin)):
    """Run the reconciliation AND record the outcome in system_checks (read by GET /health). Admin only."""
    result = reconcile_snapshots(db, record=True)
    db.commit()
    return result


def _period(start_date, end_date):
    start = parse_bound(start_date, "start_date", end_of_day=False)
    end = parse_bound(end_date, "end_date", end_of_day=True)
    if start and end and start > end:
        raise ApiError(422, "VALIDATION_ERROR", "TXN_4220",
                       "start_date must not be after end_date.",
                       {"start_date": start_date, "end_date": end_date})
    return start, end


@router.get("/reports/reversal-summary")
def reversal_summary(start_date: str | None = Query(default=None), end_date: str | None = Query(default=None),
                     db: Session = Depends(get_db), actor: str = Depends(require_admin)):
    """All reversals in a period with reasons, plus gross vs net transaction volume per currency (spec A6.3)."""
    start, end = _period(start_date, end_date)
    return reversal_report.reversal_summary(db, start, end)


@router.post("/reports/reconciliation/upi")
def upi_reconciliation_report(body: dict = Body(...), db: Session = Depends(get_db), actor: str = Depends(require_admin)):
    """Reconcile an NPCI UPI settlement file with the ledger in passes (key, time window, grouped), with an aged exceptions
    queue (Part C case study 1). Body: {"items": [{"rrn", "amount", "currency", "direction": "IN"|"OUT", "timestamp"}],
    "start_date"?, "end_date"?, "window_minutes"?}. Read-only; never posts a correction."""
    start, end = _period(body.get("start_date"), body.get("end_date"))
    report = upi_reconciliation.reconcile(db, body.get("items"), start, end, int(body.get("window_minutes", 15)))
    db.rollback()
    return report


@router.post("/reports/reconciliation/external")
def external_reconciliation_report(body: dict = Body(...), db: Session = Depends(get_db),
                                   actor: str = Depends(require_admin)):
    """Reconcile an external statement (bank / payment-gateway settlement) with the ledger (spec A6.3).
    Body: {"source": "BANK_STATEMENT"|"GATEWAY_SETTLEMENT", "items": [{"reference", "amount", "currency", "direction":
    "IN"|"OUT", "value_date"?}], "start_date"?, "end_date"?, "closing_balance"?, "record"?}. Read-only apart from the
    optional system_checks record; never posts a correction."""
    start, end = _period(body.get("start_date"), body.get("end_date"))
    report = external_reconciliation.reconcile_external(
        db, body.get("source"), body.get("items"), start, end, body.get("closing_balance"),
        record=bool(body.get("record")), actor=actor)
    if not body.get("record"):
        db.rollback()
    return report


@router.get("/reports/income-statement")
def income_statement(start_date: str | None = Query(default=None),
                     end_date: str | None = Query(default=None),
                     actor: str = Depends(require_admin),
                     db: Session = Depends(get_db)):
    """Profit and loss from REVENUE and EXPENSE accounts, per currency (admin)."""
    start, end = _period(start_date, end_date)
    return report_service.income_statement(db, start, end)


@router.get("/reports/balance-sheet")
def balance_sheet(as_of_date: str | None = Query(default=None),
                  actor: str = Depends(require_admin),
                  db: Session = Depends(get_db)):
    """Assets, liabilities and equity per currency (admin)."""
    as_of = parse_bound(as_of_date, "as_of_date", end_of_day=True)
    return report_service.balance_sheet(db, as_of)


@router.get("/reports/account-balances")
def account_balances(as_of_date: str | None = Query(default=None),
                     holder: str | None = Query(default=None, pattern="^(CUSTOMER|NOVAPAY)$"),
                     currency: str | None = Query(default=None, pattern="^[A-Z]{3}$"),
                     account_code: str | None = Query(default=None, pattern="^[0-9]{4}$"),
                     page: int = Query(default=1, ge=1),
                     page_size: int = Query(default=100, ge=1, le=500),
                     actor: str = Depends(require_admin),
                     db: Session = Depends(get_db)):
    """Per-account balances from the ledger (admin, paginated)."""
    as_of = parse_bound(as_of_date, "as_of_date", end_of_day=True)
    return report_service.account_balances(db, as_of, holder, currency,
                                           account_code, page, page_size)


@router.post("/reports/snapshots")
def create_snapshot(actor: str = Depends(require_admin),
                    db: Session = Depends(get_db)):
    """Create an immutable snapshot at the current chain head. 201 when
    created; 200 with `created: false` when one already exists for that position."""
    row, created = snapshot_service.create_snapshot(db, actor)
    return JSONResponse(status_code=201 if created else 200,
                        content={**row, "created": created})


@router.get("/reports/snapshots")
def list_snapshots(page: int = Query(default=1, ge=1),
                   page_size: int = Query(default=50, ge=1, le=200),
                   actor: str = Depends(require_admin),
                   db: Session = Depends(get_db)):
    return snapshot_service.list_snapshots(db, page, page_size)


@router.get("/reports/snapshots/{snapshot_id}")
def get_snapshot(snapshot_id: str,
                 account_id: int | None = Query(default=None),
                 page: int = Query(default=1, ge=1),
                 page_size: int = Query(default=100, ge=1, le=500),
                 actor: str = Depends(require_admin),
                 db: Session = Depends(get_db)):
    return snapshot_service.get_snapshot(db, _uuid(snapshot_id), account_id, page, page_size)


@router.get("/reports/snapshots/{snapshot_id}/verify")
def verify_snapshot(snapshot_id: str, actor: str = Depends(require_admin),
                    db: Session = Depends(get_db)):
    """Recompute from the ledger and compare; the ledger is authoritative."""
    result = snapshot_service.verify_snapshot(db, _uuid(snapshot_id))
    return JSONResponse(status_code=200 if result["status"] == "CONSISTENT" else 409,
                        content=result)


def _uuid(value: str):
    from uuid import UUID
    try:
        return UUID(value)
    except ValueError:
        raise ApiError(422, "VALIDATION_ERROR", "TXN_4220",
                       "snapshot_id must be a UUID.", {"snapshot_id": value[:40]})
