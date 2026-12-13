"""Operations support: alerts and the runtime mode (spec A10.5: alert operations; read-only mode).

* Alerts are rows in `ops_alerts` and a structured ERROR/WARNING log line on logger `novapay.ops` (the line a log
  shipper / pager integration picks up). One OPEN alert per dedupe key, so a repeating condition raises one alert.
* The runtime mode lives in `system_settings.mode` so that every API worker sees the same value. NOVAPAY_READ_ONLY=true
  forces READ_ONLY regardless of the database.
"""

import json
import logging
import threading
import time

from sqlalchemy import text

from src import config
from uuid import UUID

from src.errors import bad_request, not_found

logger = logging.getLogger("novapay.ops")
MODES = ("NORMAL", "READ_ONLY")


def raise_alert(db, severity, category, message, details=None, dedupe_key=None):
    """Create (or return the already-open) alert. Commits only the alert row; callers pass a session they own."""
    if severity not in ("INFO", "WARNING", "CRITICAL"):
        raise ValueError("bad severity")
    row = db.execute(text("""
        INSERT INTO ops_alerts (severity, category, message, details, dedupe_key)
        VALUES (:s, :c, :m, CAST(:d AS jsonb), :k)
        ON CONFLICT (dedupe_key) WHERE status = 'OPEN' AND dedupe_key IS NOT NULL DO NOTHING
        RETURNING alert_id"""), {"s": severity, "c": category, "m": message[:2000],
                                 "d": json.dumps(details or {}, default=str), "k": dedupe_key}).first()
    created = row is not None
    if not created:
        row = db.execute(text("SELECT alert_id FROM ops_alerts WHERE dedupe_key = :k AND status = 'OPEN'"),
                         {"k": dedupe_key}).first()
    db.commit()
    if created:
        level = logging.ERROR if severity == "CRITICAL" else logging.WARNING
        logger.log(level, json.dumps({"event": "ops_alert", "severity": severity, "category": category,
                                      "message": message, "alert_id": str(row[0]), "details": details or {}}, default=str))
    return {"alert_id": str(row[0]), "created": created}


def list_alerts(db, status=None, limit=100):
    rows = db.execute(text("""
        SELECT alert_id, severity, category, message, details, status, created_at, acknowledged_by, acknowledged_at
        FROM ops_alerts WHERE (CAST(:s AS text) IS NULL OR status = :s) ORDER BY created_at DESC LIMIT :n"""),
        {"s": status, "n": limit}).mappings().all()
    return [{**dict(r), "alert_id": str(r["alert_id"]),
             "created_at": r["created_at"].isoformat(),
             "acknowledged_at": r["acknowledged_at"].isoformat() if r["acknowledged_at"] else None} for r in rows]


def acknowledge_alert(db, alert_id, actor, resolve=False):
    try:
        alert_id = UUID(str(alert_id))
    except ValueError:
        raise not_found("ALERT_NOT_FOUND", "Alert not found.")
    new = "RESOLVED" if resolve else "ACKNOWLEDGED"
    row = db.execute(text("""
        UPDATE ops_alerts SET status = :n, acknowledged_by = :a, acknowledged_at = now()
        WHERE alert_id = :i AND status = 'OPEN' RETURNING alert_id"""), {"n": new, "a": actor, "i": alert_id}).first()
    if row is None:
        exists = db.execute(text("SELECT status FROM ops_alerts WHERE alert_id = :i"), {"i": alert_id}).first()
        if exists is None:
            raise not_found("ALERT_NOT_FOUND", "Alert not found.")
        raise bad_request(f"Alert is already {exists[0]}.")
    db.commit()
    return {"alert_id": str(row[0]), "status": new}


# ------------------------------------------------------------------ mode
_cache = {"value": None, "at": 0.0}
_cache_lock = threading.Lock()


def _read_mode(db):
    row = db.execute(text("SELECT value, reason, updated_by, updated_at FROM system_settings WHERE key = 'mode'")).first()
    if row is None:
        return {"mode": "NORMAL", "reason": None, "updated_by": None, "updated_at": None}
    return {"mode": row[0], "reason": row[1], "updated_by": row[2], "updated_at": row[3].isoformat()}


def current_mode(db=None, use_cache=True):
    """Return {"mode", "reason", "updated_by", "updated_at", "forced"}. Cached for MODE_CACHE_SECONDS per process."""
    if config.FORCE_READ_ONLY:
        return {"mode": "READ_ONLY", "reason": "forced by NOVAPAY_READ_ONLY", "updated_by": "ENV", "updated_at": None,
                "forced": True}
    now = time.monotonic()
    with _cache_lock:
        if use_cache and _cache["value"] is not None and now - _cache["at"] < config.MODE_CACHE_SECONDS:
            return _cache["value"]
    own = db is None
    if own:
        from src.database import SessionLocal
        db = SessionLocal()
    try:
        value = {**_read_mode(db), "forced": False}
        db.rollback()
    finally:
        if own:
            db.close()
    with _cache_lock:
        _cache["value"], _cache["at"] = value, now
    return value


def invalidate_mode_cache():
    with _cache_lock:
        _cache["value"], _cache["at"] = None, 0.0


def set_mode(db, mode, actor, reason=None):
    if mode not in MODES:
        raise bad_request(f"mode must be one of {', '.join(MODES)}.")
    db.execute(text("""
        INSERT INTO system_settings (key, value, reason, updated_by, updated_at)
        VALUES ('mode', :m, :r, :a, now())
        ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, reason = EXCLUDED.reason,
                                        updated_by = EXCLUDED.updated_by, updated_at = now()"""),
               {"m": mode, "r": reason, "a": actor})
    db.commit()
    invalidate_mode_cache()
    raise_alert(db, "WARNING" if mode == "READ_ONLY" else "INFO", "MODE_CHANGE",
                f"System mode set to {mode} by {actor}" + (f": {reason}" if reason else ""),
                {"mode": mode, "actor": actor})
    return current_mode(db, use_cache=False)
