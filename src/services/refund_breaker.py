"""Refund-ratio circuit breaker (Part C, case study 4 question 4).

If refunds of third-party payments grow out of proportion to the payments themselves within a rolling window, refund
processing is halted (HTTP 503 + Retry-After) until an operator resets it. This limits the damage of a refund-abuse
or race-condition incident: even if a bug let refunds through, the breaker caps how much can leave per window.

* The ratio is DERIVED from the immutable ledger on every check (no mutable counter), per currency, over the lines
  that post to the third-party-payable account 2002: payments credit it, refunds debit it.
  ratio = (refunded principal in window + this refund) / (third-party payment principal in window)
* It is evaluated only once the window holds at least `REFUND_BREAKER_MIN_PAYMENTS` payments, so a handful of
  refunds against a quiet window cannot trip it.
* State (CLOSED / OPEN) lives in `system_settings` ('refund_breaker') so all API workers agree. Tripping raises a
  CRITICAL operations alert. Only an operator can reset (`POST /admin/refund-breaker/reset`); there is no automatic
  half-open probe, because a refund wave is a business decision, not a transient network fault.
* Every refund is blocked while OPEN (including P2P refunds); the ratio itself is computed for third-party payments.
"""

from decimal import Decimal

from sqlalchemy import text

from src import config
from src.errors import service_unavailable
from src.services import ops_service
from src.services.transactions.common import THIRD_PARTY_TYPES, system_account_id

KEY = "refund_breaker"
REFUND_TYPES = ("REFUND_FULL", "REFUND_PARTIAL")


def enabled() -> bool:
    return config.REFUND_BREAKER_ENABLED


def state(db) -> dict:
    row = db.execute(text("SELECT value, reason, updated_by, updated_at FROM system_settings WHERE key = :k"),
                     {"k": KEY}).first()
    if row is None:
        return {"state": "CLOSED", "reason": None, "updated_by": None, "updated_at": None}
    return {"state": row[0], "reason": row[1], "updated_by": row[2], "updated_at": row[3].isoformat()}


def window_volumes(db, currency: str, minutes: int | None = None) -> dict:
    """Payments and refunds of third-party payments posted in the last `minutes`, derived from the ledger."""
    minutes = config.REFUND_BREAKER_WINDOW_MINUTES if minutes is None else minutes
    acct = system_account_id(db, "2002", currency)
    row = db.execute(text("""
        SELECT COALESCE(SUM(l.amount) FILTER (WHERE l.entry_type = 'CREDIT' AND j.transaction_type = ANY(:pay)), 0),
               COUNT(DISTINCT j.journal_id) FILTER (WHERE l.entry_type = 'CREDIT' AND j.transaction_type = ANY(:pay)),
               COALESCE(SUM(l.amount) FILTER (WHERE l.entry_type = 'DEBIT' AND j.transaction_type = ANY(:ref)), 0)
        FROM ledger_entries l JOIN journal_transactions j ON j.journal_id = l.journal_id
        WHERE l.account_id = :a AND j.status = 'POSTED'
          AND j.posted_at >= now() - make_interval(mins => :m)
    """), {"a": acct, "m": minutes, "pay": list(THIRD_PARTY_TYPES), "ref": list(REFUND_TYPES)}).one()
    payments, count, refunds = Decimal(row[0]), int(row[1]), Decimal(row[2])
    return {"currency": currency, "window_minutes": minutes, "payments_volume": payments, "payments_count": count,
            "refunds_volume": refunds, "ratio": (refunds / payments) if payments > 0 else Decimal(0)}


def status(db, currency: str = "INR") -> dict:
    v = window_volumes(db, currency)
    return {**state(db), "enabled": enabled(), "threshold_ratio": str(config.REFUND_BREAKER_RATIO),
            "min_payments": config.REFUND_BREAKER_MIN_PAYMENTS,
            "window": {**v, "payments_volume": str(v["payments_volume"]), "refunds_volume": str(v["refunds_volume"]),
                       "ratio": str(v["ratio"].quantize(Decimal("0.0001")))}}


def _persist_open(reason: str, actor: str, details: dict) -> None:
    """Own session: the refund that tripped the breaker is rejected and its transaction rolls back."""
    from src.database import SessionLocal
    s = SessionLocal()
    try:
        s.execute(text("""
            INSERT INTO system_settings (key, value, reason, updated_by, updated_at) VALUES (:k, 'OPEN', :r, :a, now())
            ON CONFLICT (key) DO UPDATE SET value = 'OPEN', reason = EXCLUDED.reason, updated_by = EXCLUDED.updated_by,
                                            updated_at = now()"""), {"k": KEY, "r": reason, "a": actor})
        s.commit()
        ops_service.raise_alert(s, "CRITICAL", "REFUND_BREAKER", reason, details, dedupe_key="refund-breaker-open")
    finally:
        s.close()


def guard(db, currency: str, amount: Decimal, third_party: bool) -> None:
    """Called by the refund handlers once the accounts are locked. Raises 503 when refunds are halted or this refund
    would push the window ratio over the threshold (which also opens the breaker)."""
    if not enabled():
        return
    st = state(db)
    if st["state"] == "OPEN":
        raise service_unavailable("Refund processing is halted by the refund-ratio circuit breaker; an operator must "
                                  "reset it.", config.REFUND_BREAKER_RETRY_AFTER)
    if not third_party:
        return
    v = window_volumes(db, currency)
    if v["payments_count"] < config.REFUND_BREAKER_MIN_PAYMENTS or v["payments_volume"] <= 0:
        return
    projected = (v["refunds_volume"] + amount) / v["payments_volume"]
    if projected > config.REFUND_BREAKER_RATIO:
        reason = (f"refund ratio {projected:.4f} would exceed {config.REFUND_BREAKER_RATIO} over the last "
                  f"{v['window_minutes']} minutes ({currency}: refunds {v['refunds_volume']} + {amount} vs payments "
                  f"{v['payments_volume']})")
        _persist_open(reason, "SYSTEM:refund-breaker",
                      {"currency": currency, "projected_ratio": str(projected), "payments_count": v["payments_count"]})
        raise service_unavailable("Refund processing halted by the refund-ratio circuit breaker.",
                                  config.REFUND_BREAKER_RETRY_AFTER)


def reset(db, actor: str, reason: str | None = None) -> dict:
    db.execute(text("""
        INSERT INTO system_settings (key, value, reason, updated_by, updated_at) VALUES (:k, 'CLOSED', :r, :a, now())
        ON CONFLICT (key) DO UPDATE SET value = 'CLOSED', reason = EXCLUDED.reason, updated_by = EXCLUDED.updated_by,
                                        updated_at = now()"""), {"k": KEY, "r": reason or "reset by operator", "a": actor})
    db.execute(text("UPDATE ops_alerts SET status = 'RESOLVED', acknowledged_by = :a, acknowledged_at = now() "
                    "WHERE dedupe_key = 'refund-breaker-open' AND status = 'OPEN'"), {"a": actor})
    db.commit()
    return state(db)
