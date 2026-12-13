"""REPORT-ONLY foreign-currency exposure and unrealised-FX report (ADR-008 Decision 3, Stage 6).

This module only READS. It never creates a journal or ledger entry, never changes a balance or a rate, and never calls
the FX revaluation handler. It answers "what would revaluation look like right now, and can every currency be valued
reliably?". It is NOT the accounting revaluation: nothing is booked to 4020, and the posting handler
(`transactions/fx.py`, type 23, guarded by ALREADY_REVALUED) is untouched and is not scheduled.

It follows the conventions of the live code so the numbers are comparable with `GET /fx/exposure` and with what the
posting handler would compute:
  * positions are debit-minus-credit over POSTED journals (`fx_service.position`);
  * the rate for a currency is the latest snapshot of the direct pair, else the opposite pair's inverse_rate
    (`fx_service.latest_snapshot` / `snapshot_status`); a rate is usable only when its status is VALID;
  * INR values are quantised to 4 decimals, ROUND_HALF_EVEN (Decimal throughout, never float);
  * unrealised target = sum(foreign 1050 position x rate) + (1050-INR carrying), where carrying = 1050-INR balance minus
    what 4020 already carries; adjustment = target - booked (gain > 0, loss < 0).

Differences from the posting path, deliberately: a missing/stale/expired rate does NOT abort the report. The currency is
listed as unvalued with its reason, no rate is invented or substituted, and the overall figures are marked incomplete
(`unrealised.adjustment` is None) instead of being computed from a partial set. The clock is injected, so a report is
reproducible; the ledger is read as it is at execution time inside one consistent snapshot (it is not rolled back to the
run date, exactly like the posting handler).
"""

from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_EVEN

from sqlalchemy import text

from src import config
from src.services import fx_service

SYSTEM_OWNER = "NOVAPAY_SYSTEM"
CENT = Decimal("0.0001")
ZERO = Decimal(0)
REPORT_VERSION = 1


def _q(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_EVEN)


def _fmt(value: Decimal | None) -> str | None:
    return None if value is None else format(_q(value), ".4f")


def _system_account(db, code: str, currency: str) -> int | None:
    """Like transactions.common.system_account_id, but returns None instead of raising when it does not exist."""
    return db.execute(text("""
        SELECT a.id FROM financial_accounts a JOIN account_catalog c ON c.id = a.catalog_id
        WHERE c.account_code = :code AND a.owner_reference = :owner AND a.currency = :cur AND a.status = 'ACTIVE'
        ORDER BY a.id LIMIT 1"""), {"code": code, "owner": SYSTEM_OWNER, "cur": currency}).scalar_one_or_none()


def _position(db, account_id: int | None) -> Decimal:
    if account_id is None:
        return ZERO
    return Decimal(db.execute(text("""
        SELECT COALESCE(SUM(CASE WHEN l.entry_type = 'DEBIT' THEN l.amount ELSE -l.amount END), 0)
        FROM ledger_entries l JOIN journal_transactions j USING (journal_id)
        WHERE l.account_id = :a AND j.status = 'POSTED'"""), {"a": account_id}).scalar_one())


def _customer_balance(db, currency: str) -> Decimal:
    """Same definition as fx_service.currency_exposure."""
    return Decimal(db.execute(text("""
        SELECT COALESCE(SUM(CASE WHEN l.entry_type = 'DEBIT' THEN l.amount ELSE -l.amount END), 0)
        FROM ledger_entries l
        JOIN journal_transactions j USING (journal_id)
        JOIN financial_accounts a ON a.id = l.account_id
        JOIN account_catalog c ON c.id = a.catalog_id
        WHERE j.status = 'POSTED' AND a.currency = :cur AND a.owner_reference <> :owner
          AND c.account_code IN ('1001', '1002', '1003')"""), {"cur": currency, "owner": SYSTEM_OWNER}).scalar_one())


def rate_for(db, currency: str, now: datetime) -> dict:
    """The rate converting 1 `currency` into the base currency at `now`, with its status. Never invents a rate.

    status: BASE | VALID | STALE | EXPIRED | NOT_YET_VALID | MISSING. `rate` is set only for BASE and VALID.
    """
    base = config.BASE_CURRENCY
    if currency == base:
        return {"currency": currency, "status": "BASE", "rate": Decimal(1), "snapshot_id": None}
    snap = (fx_service.latest_snapshot(db, currency, base, at=now)
            or fx_service.latest_snapshot(db, base, currency, at=now))
    if snap is None:
        return {"currency": currency, "status": "MISSING", "rate": None, "snapshot_id": None}
    status = fx_service.snapshot_status(snap, now)
    direct = (snap["base_currency"].strip(), snap["quote_currency"].strip()) == (currency, base)
    applied = snap["rate"] if direct else snap["inverse_rate"]
    return {
        "currency": currency, "status": status, "rate": applied if status == "VALID" else None,
        "snapshot_id": str(snap["snapshot_id"]), "source": snap["source"],
        "direction": "DIRECT" if direct else "INVERSE", "applied_rate_if_valid": str(applied),
        "captured_at": snap["captured_at"].isoformat(), "valid_from": snap["valid_from"].isoformat(),
        "valid_until": snap["valid_until"].isoformat() if snap["valid_until"] else None,
        "age_seconds": int((now - snap["captured_at"]).total_seconds()),
        "max_age_seconds": config.FX_MAX_RATE_AGE_MINUTES * 60,
    }


def _public_rate(r: dict) -> dict:
    out = {k: v for k, v in r.items() if k != "rate"}
    out["rate"] = str(r["rate"]) if r["rate"] is not None else None
    return out


def compute_fx_report(db, now: datetime | None = None, run_date=None) -> dict:
    """Build the report from the ledger visible to `db`. Reads only."""
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    base = config.BASE_CURRENCY
    errors: list[dict] = []

    head = db.execute(text("SELECT last_position, last_hash FROM ledger_chain_state WHERE id = 1")).first()
    ledger = {"last_position": head[0] if head else None, "last_hash": head[1] if head else None}

    acct_inr_1050, acct_inr_4020 = _system_account(db, "1050", base), _system_account(db, "4020", base)
    for code, acct in (("1050", acct_inr_1050), ("4020", acct_inr_4020)):
        if acct is None:
            errors.append({"code": "MISSING_SYSTEM_ACCOUNT", "detail": f"no active {code}-{base} system account"})

    rows, unvalued, rate_issues, valued_positions = [], [], [], []
    total_customer_inr, value_sum, exposure_complete = ZERO, ZERO, True

    for cur in [base] + fx_service.foreign_currencies(db):
        rate = rate_for(db, cur, now)
        customer = _customer_balance(db, cur)
        holding = _system_account(db, "1050", cur)
        if holding is None and cur != base:
            errors.append({"code": "MISSING_SYSTEM_ACCOUNT", "detail": f"no active 1050-{cur} system account"})
        fx_pos = _position(db, holding)
        usable = rate["rate"] is not None
        row = {
            "currency": cur,
            "customer_balances": _fmt(customer),
            "fx_position": _fmt(fx_pos),
            "rate": _public_rate(rate),
            "valued": usable,
            "inr_equivalent": _fmt(customer * rate["rate"]) if usable else None,
            "fx_position_inr_value": _fmt(fx_pos * rate["rate"]) if usable and cur != base else None,
        }
        rows.append(row)
        if rate["status"] not in ("BASE", "VALID"):
            rate_issues.append({"currency": cur, "status": rate["status"], "snapshot_id": rate.get("snapshot_id"),
                                "age_seconds": rate.get("age_seconds"), "max_age_seconds": rate.get("max_age_seconds")})
        if usable:
            total_customer_inr += customer * rate["rate"]
        elif customer != 0:
            exposure_complete = False
        if cur != base and fx_pos != 0:
            if usable:
                inr_value = _q(fx_pos * rate["rate"])
                value_sum += inr_value
                valued_positions.append({"currency": cur, "position": _fmt(fx_pos), "rate": str(rate["rate"]),
                                         "snapshot_id": rate["snapshot_id"], "inr_value": _fmt(inr_value)})
        if not usable and (customer != 0 or (cur != base and fx_pos != 0)):
            unvalued.append({"currency": cur, "reason": rate["status"], "customer_balances": _fmt(customer),
                             "fx_position": _fmt(fx_pos), "snapshot_id": rate.get("snapshot_id")})

    positions_unvalued = [u for u in unvalued if Decimal(u["fx_position"]) != 0]
    booked = -_position(db, acct_inr_4020)                       # credit-normal, as in fx_service.unrealised_plan
    inr_balance = _position(db, acct_inr_1050)
    carrying = inr_balance - booked
    unrealised = {
        "basis": "REPORT_ONLY_NOT_POSTED",
        "booked_4020_inr": _fmt(booked), "inr_carrying": _fmt(carrying),
        "valued_foreign_positions_inr": _fmt(value_sum), "positions": valued_positions,
        "attribution": "AGGREGATE_ONLY",
        "attribution_note": ("The INR carrying amount is held only in aggregate on 1050-INR, so the difference cannot be "
                             "split by currency without inventing a cost basis; per-currency market values are listed."),
    }
    if positions_unvalued or acct_inr_1050 is None or acct_inr_4020 is None:
        unrealised.update(complete=False, target_inr=None, adjustment_inr=None, direction=None,
                          revaluation_required=None)
    else:
        target = value_sum + carrying
        adjustment = _q(target - booked)
        unrealised.update(complete=True, target_inr=_fmt(target), adjustment_inr=_fmt(adjustment),
                          direction="GAIN" if adjustment > 0 else "LOSS" if adjustment < 0 else "NONE",
                          revaluation_required=adjustment != 0)

    complete = bool(unrealised["complete"]) and exposure_complete and not unvalued and not errors
    exposure_nonzero = [r["currency"] for r in rows if Decimal(r["customer_balances"]) != 0
                        or Decimal(r["fx_position"]) != 0]
    if complete:
        summary = (f"COMPLETE exposure_currencies={','.join(exposure_nonzero) or 'none'} "
                   f"unrealised={unrealised['direction']} adjustment_inr={unrealised['adjustment_inr']} (not posted)")
    else:
        summary = (f"INCOMPLETE unvalued={','.join(u['currency'] for u in unvalued) or 'none'} "
                   f"errors={len(errors)} rate_issues={','.join(i['currency'] + ':' + i['status'] for i in rate_issues) or 'none'}"
                   " (nothing posted)")
    return {
        "job": "fx_revaluation_report", "report_version": REPORT_VERSION, "mode": "REPORT_ONLY", "posting": "NONE",
        "run_date": run_date.isoformat() if run_date else None, "evaluated_at": now.isoformat(),
        "base_currency": base, "max_rate_age_minutes": config.FX_MAX_RATE_AGE_MINUTES,
        "ledger": ledger, "currencies": rows,
        "total_customer_exposure_inr": _fmt(total_customer_inr), "exposure_complete": exposure_complete,
        "rate_issues": rate_issues, "unvalued": unvalued, "errors": errors, "unrealised": unrealised,
        "complete": complete, "check_status": "OK" if complete else "WARNING", "summary": summary,
    }
