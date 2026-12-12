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
fx_provider_breaker = CircuitBreaker(
    "fx-rate-provider", failure_threshold=config.BREAKER_FAILURE_THRESHOLD,
    window_seconds=config.BREAKER_WINDOW_SECONDS, cooldown_seconds=config.BREAKER_COOLDOWN_SECONDS)

# Optional live rate feed. No provider is configured by default (the repository has no live feed): rates are then
# ingested by an administrator and a stale rate is REJECTED (TXN_4060). When a provider IS configured, a stale rate
# first triggers a refresh through the circuit breaker; if the provider is down (call fails / circuit open) the most
# recent cached rate may be used with an explicit warning and a wider spread (spec A10.5).
_rate_provider = None
_last_refresh_failed = False


def set_rate_provider(fn):
    """fn() -> iterable of (base, quote, Decimal rate, source). None removes the provider. Returns the previous one."""
    global _rate_provider, _last_refresh_failed
    previous, _rate_provider, _last_refresh_failed = _rate_provider, fn, False
    return previous


def provider_degraded() -> bool:
    """True when a provider is configured but currently unusable (open/half-open circuit or the last refresh failed)."""
    return _rate_provider is not None and (fx_provider_breaker.state != "CLOSED" or _last_refresh_failed)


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


def refresh_from_provider(db):
    """Try to pull fresh rates. Returns True on success, False when the provider is down or unconfigured."""
    global _last_refresh_failed
    if _rate_provider is None:
        return False
    try:
        ingest_from_provider(db, _rate_provider)
    except Exception:                       # CircuitOpenError or any provider failure
        _last_refresh_failed = True
        db.rollback()
        return False
    _last_refresh_failed = False
    return True


def resolve_rate_ex(db, source, target, snapshot_id=None, allow_fallback=False):
    """Like resolve_rate, but returns a dict and can degrade gracefully (spec A10.5).

    -> {"snapshot", "rate", "direction", "fallback": bool, "warning": str | None, "extra_spread": Decimal}
    A snapshot that is merely STALE/EXPIRED is replaced by a fresh one if the provider can supply it; if the
    provider is degraded and the cached snapshot is no older than FX_FALLBACK_MAX_AGE_HOURS it is used with
    fallback=True, a warning, and extra_spread (added to the markup by the caller). NOT_YET_VALID and missing
    rates are never papered over.
    """
    try:
        snap, rate, direction = resolve_rate(db, source, target, snapshot_id)
        return {"snapshot": snap, "rate": rate, "direction": direction, "fallback": False, "warning": None,
                "extra_spread": Decimal(0)}
    except ApiError as exc:
        details = exc.details or {}
        if not (allow_fallback and exc.code == "TXN_4060" and details.get("status") in ("STALE", "EXPIRED")
                and _rate_provider is not None):
            raise
        if refresh_from_provider(db):                  # the provider answered: it is NOT degraded
            if snapshot_id is not None:
                raise                                  # a PINNED snapshot is stale; the caller must pin a fresh one
            snap, rate, direction = resolve_rate(db, source, target, None)     # unpinned: use the refreshed rate
            return {"snapshot": snap, "rate": rate, "direction": direction, "fallback": False, "warning": None,
                    "extra_spread": Decimal(0)}
        snap = db.execute(text("SELECT * FROM exchange_rate_snapshots WHERE snapshot_id = :i"),
                          {"i": details["snapshot_id"]}).mappings().first()
        age = datetime.now(timezone.utc) - snap["captured_at"]
        if age > timedelta(hours=config.FX_FALLBACK_MAX_AGE_HOURS):
            raise business_rule(
                "STALE_RATE", "TXN_4060",
                f"The FX rate provider is unavailable and the cached rate is older than "
                f"{config.FX_FALLBACK_MAX_AGE_HOURS} hours; conversion is not possible right now.",
                {**details, "fallback_refused": "cached rate too old"})
        pair = (snap["base_currency"].strip(), snap["quote_currency"].strip())
        direct = pair == (source, target)
        warning = (f"FX rate provider unavailable: using the cached {pair[0]}/{pair[1]} rate captured "
                   f"{snap['captured_at'].isoformat()} (age {int(age.total_seconds() // 60)} min). "
                   f"A wider spread of +{config.FX_FALLBACK_EXTRA_SPREAD * 100:.2f}% was applied.")
        return {"snapshot": snap, "rate": snap["rate"] if direct else snap["inverse_rate"],
                "direction": "DIRECT" if direct else "INVERSE", "fallback": True, "warning": warning,
                "extra_spread": config.FX_FALLBACK_EXTRA_SPREAD}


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
