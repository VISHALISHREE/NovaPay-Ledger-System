from datetime import datetime
from decimal import Decimal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import text
from sqlalchemy.orm import Session

from src.database import get_db
from src.errors import forbidden, not_found, service_unavailable, unauthenticated
from src.services import fx_service
from src.middleware.security import authorize_journal, require_actor, require_admin
from src.services.transactions.common import is_privileged
from src.utils.circuit_breaker import CircuitOpenError

router = APIRouter(tags=["FX"])


class RateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    base_currency: str = Field(pattern=r"^[A-Z]{3}$")
    quote_currency: str = Field(pattern=r"^[A-Z]{3}$")
    rate: Decimal = Field(gt=0, max_digits=18, decimal_places=8)
    source: str = Field(min_length=1, max_length=50)
    valid_from: datetime | None = None
    valid_until: datetime | None = None
    captured_at: datetime | None = None

    @field_validator("rate", mode="before")
    @classmethod
    def _no_float(cls, v):
        if isinstance(v, float):
            raise ValueError("rate must be a string or integer, not a float.")
        return v


def _snapshot_json(s):
    return {
        "snapshot_id": str(s["snapshot_id"]),
        "base_currency": s["base_currency"].strip(),
        "quote_currency": s["quote_currency"].strip(),
        "rate": str(s["rate"]), "inverse_rate": str(s["inverse_rate"]),
        "source": s["source"],
        "captured_at": s["captured_at"].isoformat(),
        "valid_from": s["valid_from"].isoformat(),
        "valid_until": s["valid_until"].isoformat() if s["valid_until"] else None,
        "status": fx_service.snapshot_status(s),
    }


@router.post("/fx/rates", status_code=201)
def ingest_rate(body: RateIn, x_user_id: str | None = Header(default=None),
                db: Session = Depends(get_db)):
    """Store a new immutable rate snapshot (administrative actors only)."""
    if not x_user_id:
        raise unauthenticated("X-User-Id header is required.")
    if not is_privileged(x_user_id):
        raise forbidden("Rate ingestion requires an administrative actor.")
    try:
        snapshot_id = fx_service.ingest_rate(
            db, body.base_currency, body.quote_currency, body.rate,
            body.source, x_user_id, body.valid_from, body.valid_until,
            body.captured_at)
    except CircuitOpenError as exc:
        raise service_unavailable(str(exc), exc.retry_after)
    snap = db.execute(text("SELECT * FROM exchange_rate_snapshots "
                           "WHERE snapshot_id = :i"), {"i": snapshot_id}).mappings().first()
    return _snapshot_json(snap)


@router.get("/fx/rates/current")
def current_rate(base: str = Query(pattern=r"^[A-Z]{3}$"),
                 quote: str = Query(pattern=r"^[A-Z]{3}$"),
                 db: Session = Depends(get_db), actor: str = Depends(require_actor)):
    """Market rate data (no customer information): any authenticated actor."""
    snap = fx_service.latest_snapshot(db, base, quote)
    if snap is None:
        raise not_found("RATE_NOT_FOUND", f"No rate for {base}/{quote}.")
    return _snapshot_json(snap)


@router.get("/fx/rates/{snapshot_id}")
def get_rate(snapshot_id: UUID, db: Session = Depends(get_db),
             actor: str = Depends(require_actor)):
    """Market rate data (no customer information): any authenticated actor."""
    snap = db.execute(text("SELECT * FROM exchange_rate_snapshots "
                           "WHERE snapshot_id = :i"), {"i": snapshot_id}).mappings().first()
    if snap is None:
        raise not_found("RATE_NOT_FOUND", "Rate snapshot not found.")
    return _snapshot_json(snap)


@router.get("/fx/conversions/{journal_id}")
def get_conversion(journal_id: UUID, db: Session = Depends(get_db),
                   actor: str = Depends(require_actor)):
    """FX audit record for a conversion journal: participant or administrative actor
    (same policy and the same 404 as GET /transactions/{id})."""
    authorize_journal(db, actor, journal_id)
    row = db.execute(text("SELECT * FROM fx_conversions WHERE journal_id = :j"),
                     {"j": journal_id}).mappings().first()
    if row is None:
        raise not_found("TRANSACTION_NOT_FOUND", "FX conversion not found.")
    out = {k: (str(v) if not isinstance(v, (int, str)) else v) for k, v in row.items()}
    return out


@router.get("/reports/currency-exposure")
def currency_exposure(db: Session = Depends(get_db), actor: str = Depends(require_admin)):
    """Balances per currency with INR-equivalent at current valid rates (institution-wide: admin only)."""
    return fx_service.currency_exposure(db)
