from datetime import date, datetime, time, timezone

from fastapi import APIRouter, Depends, Query
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from src.database import get_db
from src.errors import ApiError, bad_request
from src.middleware.security import require_admin
from src.services.anomaly_service import detect_anomalies
from src.services.audit_service import verify_chain

router = APIRouter(prefix="/audit", tags=["Audit"])


def _parse_bound(value: str | None, name: str, end_of_day: bool):
    """ISO date -> start/end of that UTC day; ISO datetime -> as given."""

    if value is None or value == "":
        return None
    try:
        if len(value) == 10:
            d = date.fromisoformat(value)
            return datetime.combine(d, time.max if end_of_day else time.min,
                                    tzinfo=timezone.utc)
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise bad_request(f"{name} must be an ISO-8601 date or datetime.",
                          {name: value[:40]})
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


@router.get("/export")
def export(
    from_date: date = Query(description="First effective date (inclusive, UTC)."),
    to_date: date = Query(description="Last effective date (inclusive, UTC)."),
    actor: str = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """Complete, tamper-evident export of the ledger for a period (regulatory request): every entry in the contiguous
    chain span of the period with its hash, the anchor, the chain head, a content digest and an optional HMAC signature.
    Verify offline with `python scripts/ledger_export.py verify FILE`."""
    from src import config
    from src.services import ledger_export
    return ledger_export.build_export(db, from_date, to_date, config.EXPORT_SIGNING_KEY, config.EXPORT_SIGNING_KEY_ID)


@router.get("/verify")
def verify(
    start_date: str | None = Query(default=None, description=(
        "ISO date/datetime; only entries recorded (created_at) on/after it "
        "define the verified chain span.")),
    end_date: str | None = Query(default=None, description=(
        "ISO date (inclusive, end of UTC day) or datetime.")),
    from_date: str | None = Query(default=None, description="Alias of start_date (specification name)."),
    to_date: str | None = Query(default=None, description="Alias of end_date (specification name)."),
    actor: str = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """Verify the hash chain (whole ledger, or a date-bounded slice anchored to
    the preceding entry's hash).

    200 = verified; 409 = integrity failure (body lists exact failed chain
    positions); 401/403 = not an admin; 422 = bad date input.
    """

    start_date = start_date or from_date
    end_date = end_date or to_date
    start = _parse_bound(start_date, "start_date", end_of_day=False)
    end = _parse_bound(end_date, "end_date", end_of_day=True)
    if start and end and start > end:
        raise ApiError(422, "VALIDATION_ERROR", "TXN_4220",
                       "start_date must not be after end_date.",
                       {"start_date": start_date, "end_date": end_date})

    result = verify_chain(db, start, end)
    status = 200 if result["status"] == "VERIFIED" else 409
    return JSONResponse(status_code=status, content=result)


@router.get("/anomalies")
def anomalies(
    include_heuristics: bool = Query(default=False, description=(
        "Also run review-prompt heuristics (large round amounts).")),
    actor: str = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """Deterministic anomaly report. 200 when clean; 200 with status
    ANOMALIES_FOUND otherwise (the report itself is the payload)."""

    return detect_anomalies(db, include_heuristics=include_heuristics)
