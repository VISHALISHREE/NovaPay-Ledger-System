"""Exchange-rate management, validity/staleness checks, revaluation inputs
and the currency exposure report (spec A3, A6.3)."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_EVEN

from sqlalchemy import text

from app import config
from app.errors import ApiError, business_rule, not_found, validation_error
from app.services.transactions.common import system_account_id
from app.utils.circuit_breaker import CircuitBreaker, CircuitOpenError

EIGHT = Decimal("0.00000001")
fx_provider_breaker = CircuitBreaker("fx-rate-provider")


def q8(value: Decimal) -> Decimal:
    return value.quantize(EIGHT, rounding=ROUND_HALF_EVEN)


def ingest_rate(db, base, quote, rate, source, actor,
                valid_from=None, valid_until=None, captured_at=None):
    """Insert a NEW immutable snapshot (never updates an existing one)."""

    base, quote = base.upper(), quote.upper()
    if base == quote:
        raise validation_error("Base and quote currency must differ.")
    if rate <= 0:
        raise validation_error("Rate must be positive.")
    now = datetime.now(timezone.utc)
    valid_from = valid_from or now
    captured_at = captured_at or now
    if valid_until is not None and valid_until <= valid_from:
        raise validation_error("valid_until must be after valid_from.")

    inverse = q8(Decimal(1) / rate)
    rate = q8(rate)
    if rate <= 0 or inverse <= 0:
        raise validation_error("Rate is outside the representable range.")

    row = db.execute(text("""
        INSERT INTO exchange_rate_snapshots
            (base_currency, quote_currency, rate, inverse_rate, source,
             captured_at, valid_from, valid_until, created_by)
        VALUES (:b, :q, :r, :i, :s, :c, :vf, :vu, :u)
        RETURNING snapshot_id
    """), {"b": base, "q": quote, "r": rate, "i": inverse, "s": source,
           "c": captured_at, "vf": valid_from, "vu": valid_until,
           "u": actor}).scalar_one()
    db.commit()
    return row


def latest_snapshot(db, base, quote, at=None):
    return db.execute(text("""
        SELECT * FROM exchange_rate_snapshots
        WHERE base_currency = :b AND quote_currency = :q AND valid_from <= :t
        ORDER BY valid_from DESC, created_at DESC LIMIT 1
    """), {"b": base, "q": quote,
           "t": at or datetime.now(timezone.utc)}).mappings().first()


def snapshot_status(snap, now=None) -> str:
    now = now or datetime.now(timezone.utc)
    if snap["valid_from"] > now:
        return "NOT_YET_VALID"
    if snap["valid_until"] is not None and now >= snap["valid_until"]:
        return "EXPIRED"
    if now - snap["captured_at"] > timedelta(minutes=config.FX_MAX_RATE_AGE_MINUTES):
        return "STALE"
    return "VALID"


def _reject_if_unusable(snap):
    status = snapshot_status(snap)
    if status != "VALID":
        raise business_rule(
            "STALE_RATE", "TXN_4060",
            f"Exchange rate snapshot is {status.replace('_', ' ').lower()}; "
            f"refresh the rate and retry.",
            {"snapshot_id": str(snap["snapshot_id"]), "status": status,
             "captured_at": snap["captured_at"].isoformat(),
             "valid_until": (snap["valid_until"].isoformat()
                             if snap["valid_until"] else None)})


def resolve_rate(db, source, target, snapshot_id=None):
    """Return (snapshot, applied_rate, direction) for converting source->target.

    The rate is the direct pair's `rate`, or the opposite pair's stored
    `inverse_rate`. Stale/expired/future snapshots are rejected.
    """

    if snapshot_id is not None:
        snap = db.execute(text(
            "SELECT * FROM exchange_rate_snapshots WHERE snapshot_id = :i"),
            {"i": snapshot_id}).mappings().first()
        if snap is None:
            raise not_found("RATE_NOT_FOUND", "Rate snapshot not found.")
        pair = (snap["base_currency"].strip(), snap["quote_currency"].strip())
        if pair not in ((source, target), (target, source)):
            raise business_rule("RATE_NOT_FOUND", "TXN_4061",
                                "The snapshot is for a different currency pair.")
        _reject_if_unusable(snap)
    else:
        snap = (latest_snapshot(db, source, target)
                or latest_snapshot(db, target, source))
        if snap is None:
            raise business_rule(
                "RATE_NOT_FOUND", "TXN_4061",
                f"No exchange rate available for {source}/{target}.")
        # prefer whichever orientation has a snapshot; check usability
        _reject_if_unusable(snap)

    if (snap["base_currency"].strip(), snap["quote_currency"].strip()) == (source, target):
        return snap, snap["rate"], "DIRECT"
    return snap, snap["inverse_rate"], "INVERSE"


def to_inr_rate(db, currency):
    """Valid rate converting 1 unit of `currency` into INR (or None)."""

    if currency == config.BASE_CURRENCY:
        return None, Decimal(1), "BASE"
    try:
        snap, rate, _ = resolve_rate(db, currency, config.BASE_CURRENCY)
        return snap, rate, "VALID"
    except ApiError as exc:
        return None, None, exc.error_type


# ------------------------------------------------------------- positions

def position(db, code, currency) -> Decimal:
    """Debit-minus-credit balance of a system account (all POSTED entries)."""

    acct = system_account_id(db, code, currency)
    return Decimal(db.execute(text("""
        SELECT COALESCE(SUM(CASE WHEN l.entry_type='DEBIT' THEN l.amount
                                 ELSE -l.amount END), 0)
        FROM ledger_entries l JOIN journal_transactions j USING (journal_id)
        WHERE l.account_id = :a AND j.status = 'POSTED'
    """), {"a": acct}).scalar_one())


def foreign_currencies(db):
    return [r[0].strip() for r in db.execute(text(
        "SELECT DISTINCT currency FROM financial_accounts "
        "WHERE owner_reference = 'NOVAPAY_SYSTEM' AND currency <> :b "
        "ORDER BY 1"), {"b": config.BASE_CURRENCY}).all()
        if r[0].strip() != config.BASE_CURRENCY]


def unrealised_plan(db):
    """Compute the revaluation adjustment (spec A3.3). See ADR-007.

    target = sum(1050 foreign position * closing rate) + (1050-INR carrying)
    where carrying = 1050-INR balance - already booked 4020 balance.
    adjustment = target - booked  (gain > 0, loss < 0)
    """

    booked = -position(db, "4020", config.BASE_CURRENCY)     # credit-normal
    inr_balance = position(db, "1050", config.BASE_CURRENCY)
    carrying = inr_balance - booked

    positions, value = [], Decimal(0)
    for cur in foreign_currencies(db):
        bal = position(db, "1050", cur)
        if bal == 0:
            continue
        snap, rate, _ = resolve_rate(db, cur, config.BASE_CURRENCY)
        inr = (bal * rate).quantize(Decimal("0.0001"), rounding=ROUND_HALF_EVEN)
        value += inr
        positions.append({"currency": cur, "position": str(bal),
                          "rate": str(rate), "inr_value": str(inr),
                          "snapshot_id": str(snap["snapshot_id"])})

    target = value + carrying
    return {"booked": booked, "target": target, "adjustment": target - booked,
            "positions": positions, "carrying": carrying}


# -------------------------------------------------------------- exposure

def currency_exposure(db):
    rows, total = [], Decimal(0)
    currencies = [config.BASE_CURRENCY] + foreign_currencies(db)
    for cur in currencies:
        customer = Decimal(db.execute(text("""
            SELECT COALESCE(SUM(CASE WHEN l.entry_type='DEBIT' THEN l.amount
                                     ELSE -l.amount END), 0)
            FROM ledger_entries l
            JOIN journal_transactions j USING (journal_id)
            JOIN financial_accounts a ON a.id = l.account_id
            JOIN account_catalog c ON c.id = a.catalog_id
            WHERE j.status='POSTED' AND a.currency = :cur
              AND a.owner_reference <> 'NOVAPAY_SYSTEM'
              AND c.account_code IN ('1001','1002','1003')
        """), {"cur": cur}).scalar_one())
        snap, rate, status = to_inr_rate(db, cur)
        fx_pos = position(db, "1050", cur)
        row = {
            "currency": cur,
            "customer_balances": format(customer, ".4f"),
            "fx_position": format(fx_pos, ".4f"),
            "rate_to_inr": str(rate) if rate is not None else None,
            "rate_status": status,
            "rate_snapshot_id": str(snap["snapshot_id"]) if snap else None,
            "inr_equivalent": (format(
                (customer * rate).quantize(Decimal("0.0001")), ".4f")
                if rate is not None else None),
        }
        if rate is not None:
            total += customer * rate
        rows.append(row)
    return {"base_currency": config.BASE_CURRENCY, "currencies": rows,
            "total_customer_exposure_inr": format(
                total.quantize(Decimal("0.0001")), ".4f"),
            "as_of": datetime.now(timezone.utc).isoformat()}


def ingest_from_provider(db, provider, actor="FX_PROVIDER"):
    """Pull rates from an external provider through the circuit breaker.
    provider() -> iterable of (base, quote, Decimal rate, source)."""

    rates = fx_provider_breaker.call(provider)
    ids = []
    for base, quote, rate, source in rates:
        ids.append(ingest_rate(db, base, quote, Decimal(rate), source, actor))
    return ids
