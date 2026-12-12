"""Operations endpoints (administrative actors only): runtime mode, alerts, retry/dead-letter queues, quarantine,
dependency health. Spec A10.5 graceful degradation."""

from fastapi import APIRouter, Body, Depends, Query
from sqlalchemy.orm import Session

from app import integrations, metrics
from app.database import get_db
from app.errors import bad_request, service_unavailable
from app.security import require_admin
from app.services import ops_service, quarantine_service, retry_queue

router = APIRouter(prefix="/admin", tags=["Operations"])


@router.get("/mode")
def get_mode(actor: str = Depends(require_admin), db: Session = Depends(get_db)):
    return ops_service.current_mode(db, use_cache=False)


@router.put("/mode")
def put_mode(body: dict = Body(...), actor: str = Depends(require_admin), db: Session = Depends(get_db)):
    """Switch between NORMAL and READ_ONLY. In READ_ONLY every state-changing call returns 503 + Retry-After while
    balance queries, statements and reports keep working."""
    return ops_service.set_mode(db, str(body.get("mode", "")).upper(), actor, body.get("reason"))


@router.get("/metrics")
def get_metrics(actor: str = Depends(require_admin), db: Session = Depends(get_db)):
    """Operational metrics (spec A10.3): latency p50/p95/p99 and success/failure by transaction type (this worker's view), the
    trial-balance discrepancy count and hash-chain verification status from the latest recorded checks."""
    from sqlalchemy import text
    snap = metrics.snapshot()
    checks = {r[0]: {"status": r[1], "detail": r[2], "checked_at": r[3].isoformat()} for r in db.execute(text(
        "SELECT check_name, status, detail, checked_at FROM system_checks WHERE check_name IN "
        "('trial_balance_reconciliation', 'scheduler:hash_chain_verification', 'scheduler:eod_trial_balance')")).all()}
    tb = checks.get("trial_balance_reconciliation")
    return {**snap, "trial_balance": {"discrepancy_count": 0 if (tb and tb["status"] == "OK") else (None if tb is None else 1), "last_check": tb},
            "hash_chain": checks.get("scheduler:hash_chain_verification") or {"status": "NOT_RUN_BY_SCHEDULER"},
            "breakers": integrations.breaker_states()}


@router.get("/dependencies")
def dependencies(actor: str = Depends(require_admin)):
    """Circuit-breaker state of every external dependency."""
    return {"breakers": integrations.breaker_states()}


@router.get("/alerts")
def alerts(status: str | None = Query(default=None), actor: str = Depends(require_admin),
           db: Session = Depends(get_db)):
    return {"alerts": ops_service.list_alerts(db, status)}


@router.post("/alerts/{alert_id}/acknowledge")
def acknowledge(alert_id: str, body: dict = Body(default={}), actor: str = Depends(require_admin),
                db: Session = Depends(get_db)):
    return ops_service.acknowledge_alert(db, alert_id, actor, resolve=bool(body.get("resolve")))


@router.get("/queues")
def queues(status: str | None = Query(default=None), actor: str = Depends(require_admin),
           db: Session = Depends(get_db)):
    return {"queue": retry_queue.list_queue(db, status)}


@router.post("/queues/run")
def run_queue(actor: str = Depends(require_admin)):
    if ops_service.current_mode()["mode"] == "READ_ONLY":
        raise service_unavailable("The system is in read-only mode; queued payments are not processed.", 60)
    return retry_queue.process_due()


@router.get("/dead-letters")
def dead_letters(status: str | None = Query(default="DEAD"), actor: str = Depends(require_admin),
                 db: Session = Depends(get_db)):
    return {"dead_letters": retry_queue.list_dead_letters(db, status)}


@router.post("/dead-letters/{dlq_id}/resolve")
def resolve_dead_letter(dlq_id: str, body: dict = Body(...), actor: str = Depends(require_admin),
                        db: Session = Depends(get_db)):
    return retry_queue.resolve_dead_letter(db, dlq_id, str(body.get("action", "")), actor, body.get("note"))


@router.get("/quarantine")
def quarantine(status: str | None = Query(default="QUARANTINED"), actor: str = Depends(require_admin),
               db: Session = Depends(get_db)):
    return {"quarantined": quarantine_service.list_quarantined(db, status)}


@router.post("/quarantine/scan")
def quarantine_scan(actor: str = Depends(require_admin), db: Session = Depends(get_db)):
    """Verify the chain and quarantine failing entries; always 200 (the body says what was found)."""
    return quarantine_service.scan_and_quarantine(db, actor)


@router.post("/quarantine/{chain_position}/release")
def quarantine_release(chain_position: int, body: dict = Body(...), actor: str = Depends(require_admin),
                       db: Session = Depends(get_db)):
    if not isinstance(body, dict):
        raise bad_request("Body must be a JSON object.")
    return quarantine_service.release(db, chain_position, actor, body.get("note", ""))
