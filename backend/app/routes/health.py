import time

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.security import require_admin
from app.database import get_db
from app.services import archive_service

router = APIRouter(tags=["Health"])


@router.get("/health")
def health(db: Session = Depends(get_db)):
    """Liveness + readiness detail: database connectivity and latency, archive
    partition status, last recorded trial-balance verification (spec A9).
    200 when the database answers, 503 otherwise. Contains no secrets and no
    financial data, so it is safe for load balancers."""

    body = {"status": "ok", "service": "novapay-ledger-api"}
    started = time.perf_counter()
    try:
        db.execute(text("SELECT 1"))
    except Exception:
        body.update(status="unavailable", database={"status": "down"})
        return JSONResponse(status_code=503, content=body)
    body["database"] = {"status": "up",
                        "latency_ms": round((time.perf_counter() - started) * 1000, 2)}
    try:
        body["partitions"] = archive_service.partition_status(db)
        row = db.execute(text("""SELECT status, checked_at FROM system_checks
                                 WHERE check_name = 'trial_balance_reconciliation'""")).first()
        body["last_trial_balance_verification"] = (
            {"status": row[0], "checked_at": row[1].isoformat()} if row else None)
        migrations = db.execute(text("SELECT COUNT(*) FROM schema_migrations")).scalar_one()
        body["schema_migrations_applied"] = migrations
    except Exception:
        db.rollback()
        body["status"] = "degraded"
        body["detail"] = "schema not fully migrated"
    return body


@router.get("/health/database")
def database_health(db: Session = Depends(get_db), actor: str = Depends(require_admin)):
    """Internal monitoring probe: administrative/system actors only. The public liveness probe is /health."""
    db.execute(text("SELECT 1"))
    return {"status": "ok", "database": "postgresql"}
