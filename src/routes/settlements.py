from datetime import date

from fastapi import APIRouter, Body, Depends, Response
from sqlalchemy.orm import Session

from src.database import get_db
from src.errors import bad_request
from src.middleware.security import require_admin
from src.services import settlement_service

router = APIRouter(prefix="/settlements", tags=["Settlement"])


@router.post("/runs", status_code=201)
def run(body: dict = Body(default={}), actor: str = Depends(require_admin)):
    """Run the end-of-day merchant settlement for `run_date` (default today UTC). Idempotent per date: a completed run is
    returned unchanged. Body: {"run_date"?: "YYYY-MM-DD"}."""
    try:
        d = date.fromisoformat(body["run_date"]) if body.get("run_date") else date.today()
    except ValueError:
        raise bad_request("run_date must be YYYY-MM-DD.")
    return settlement_service.run_settlement(d, actor)


@router.get("/runs/{run_id}")
def get_run(run_id: str, actor: str = Depends(require_admin), db: Session = Depends(get_db)):
    """The Settlement Report of a run: merchant, gross, fee deducted, GST, net settlement, settlement reference."""
    return settlement_service.report(db, run_id)


@router.get("/runs/{run_id}/report.csv")
def get_csv(run_id: str, actor: str = Depends(require_admin), db: Session = Depends(get_db)):
    rep = settlement_service.report(db, run_id)
    return Response(settlement_service.report_csv(rep), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="settlement-{rep["run_date"]}.csv"'})
