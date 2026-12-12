"""KYC tier, LRS (Liberalised Remittance Scheme) utilisation and TCS (spec B6 scenario 2).

Financial year: 1 April - 31 March (label "2026-27" for April 2026 - March 2027).
Utilisation is summed from `lrs_transfers` rows whose journal has NOT been reversed, so a reversed remittance frees its quota.
TCS (Section 206C(1G)): `TCS_LRS_RATE` (5%) on the part of the financial year's remittances ABOVE `TCS_LRS_THRESHOLD_INR` (INR 7 lakh).
"""

from datetime import date, datetime, timezone
from decimal import Decimal

from sqlalchemy import text

from app import config
from app.errors import bad_request, business_rule, not_found

Q4 = Decimal("0.0001")


def financial_year(d: date) -> str:
    start = d.year if d.month >= 4 else d.year - 1
    return f"{start}-{str(start + 1)[2:]}"


def month_key(d: date) -> str:
    return f"{d.year}-{d.month:02d}"


def get_profile(db, owner):
    r = db.execute(text("SELECT owner_reference, kyc_verified, kyc_tier, residency_country, pan, updated_by, updated_at "
                        "FROM customer_profiles WHERE owner_reference = :o"), {"o": owner}).mappings().first()
    if r is None:
        return None
    return {**dict(r), "residency_country": r["residency_country"].strip(), "updated_at": r["updated_at"].isoformat()}


def upsert_profile(db, owner, actor, kyc_verified, kyc_tier, residency_country="IN", pan=None):
    if not isinstance(kyc_tier, int) or not 0 <= kyc_tier <= 3:
        raise bad_request("kyc_tier must be an integer 0-3.")
    country = str(residency_country or "IN").upper()
    if len(country) != 2:
        raise bad_request("residency_country must be a 2-letter ISO code.")
    db.execute(text("""
        INSERT INTO customer_profiles (owner_reference, kyc_verified, kyc_tier, residency_country, pan, updated_by, updated_at)
        VALUES (:o, :v, :t, :c, :p, :a, now())
        ON CONFLICT (owner_reference) DO UPDATE SET kyc_verified = EXCLUDED.kyc_verified, kyc_tier = EXCLUDED.kyc_tier,
            residency_country = EXCLUDED.residency_country, pan = EXCLUDED.pan, updated_by = EXCLUDED.updated_by, updated_at = now()"""),
               {"o": owner, "v": bool(kyc_verified), "t": kyc_tier, "c": country, "p": pan, "a": actor})
    db.commit()
    return get_profile(db, owner)


def utilisation(db, owner, on: date | None = None):
    """Used so far this financial year / this month (USD equivalent and INR), excluding reversed remittances."""
    on = on or datetime.now(timezone.utc).date()
    fy, mk = financial_year(on), month_key(on)
    row = db.execute(text("""
        SELECT COALESCE(SUM(l.usd_equivalent), 0), COALESCE(SUM(l.inr_amount), 0), COALESCE(SUM(l.tcs_amount), 0),
               COALESCE(SUM(l.usd_equivalent) FILTER (WHERE l.month_key = :mk), 0), COUNT(*)
        FROM lrs_transfers l
        WHERE l.owner_reference = :o AND l.financial_year = :fy
          AND NOT EXISTS (SELECT 1 FROM journal_transactions r WHERE r.transaction_type = 'REVERSAL' AND r.status = 'POSTED'
                          AND r.reference_id = l.journal_id)"""), {"o": owner, "fy": fy, "mk": mk}).first()
    return {"financial_year": fy, "month": mk, "fy_usd": Decimal(row[0]), "fy_inr": Decimal(row[1]), "fy_tcs": Decimal(row[2]),
            "month_usd": Decimal(row[3]), "transfers": row[4]}


def limits_for_tier(tier):
    return config.LRS_TIER_LIMITS_USD.get(tier)


def remaining(profile, used):
    """-> {"monthly_usd", "annual_usd"} still available (None = not allowed)."""
    lim = limits_for_tier(profile["kyc_tier"]) if profile and profile["kyc_verified"] else None
    if lim is None or profile["kyc_tier"] < config.LRS_MIN_TIER:
        return None
    monthly = max(lim[0] - used["month_usd"], Decimal(0))
    annual = max(min(lim[1], config.LRS_ANNUAL_CAP_USD) - used["fy_usd"], Decimal(0))
    return {"monthly_usd": monthly, "annual_usd": annual}


def tcs_for(prior_inr: Decimal, this_inr: Decimal) -> Decimal:
    """5% on the portion of (prior + this) above the threshold that has not already been taxed."""
    taxable = max(prior_inr + this_inr - max(prior_inr, config.TCS_LRS_THRESHOLD_INR), Decimal(0))
    return (taxable * config.TCS_LRS_RATE).quantize(Q4)


def check_eligibility(profile, used, usd_equivalent):
    """Raise the precise business error if the remittance is not allowed; return the quota left AFTER it."""
    if profile is None or not profile["kyc_verified"]:
        raise business_rule("KYC_REQUIRED", "TXN_4036", "A KYC-verified customer profile is required for international transfers.")
    if profile["kyc_tier"] < config.LRS_MIN_TIER:
        raise business_rule("KYC_TIER_INSUFFICIENT", "TXN_4037",
                            f"KYC tier {profile['kyc_tier']} does not allow international transfers (minimum tier {config.LRS_MIN_TIER}).",
                            {"kyc_tier": profile["kyc_tier"], "minimum_tier": config.LRS_MIN_TIER})
    left = remaining(profile, used)
    month_lim, year_lim = limits_for_tier(profile["kyc_tier"])
    if usd_equivalent > left["monthly_usd"]:
        raise business_rule("LRS_MONTHLY_LIMIT_EXCEEDED", "TXN_4038",
                            f"The tier-{profile['kyc_tier']} monthly international limit of USD {month_lim} would be exceeded.",
                            {"limit_usd": str(month_lim), "used_this_month_usd": str(used["month_usd"]),
                             "requested_usd": str(usd_equivalent), "remaining_usd": str(left["monthly_usd"])})
    if usd_equivalent > left["annual_usd"]:
        cap = min(year_lim, config.LRS_ANNUAL_CAP_USD)
        raise business_rule("LRS_ANNUAL_LIMIT_EXCEEDED", "TXN_4039",
                            f"The LRS limit of USD {cap} for financial year {used['financial_year']} would be exceeded.",
                            {"limit_usd": str(cap), "used_this_financial_year_usd": str(used["fy_usd"]),
                             "requested_usd": str(usd_equivalent), "remaining_usd": str(left["annual_usd"]),
                             "financial_year": used["financial_year"]})
    return {"monthly_usd": left["monthly_usd"] - usd_equivalent, "annual_usd": left["annual_usd"] - usd_equivalent}


def utilisation_report(db, owner, on=None):
    profile = get_profile(db, owner)
    used = utilisation(db, owner, on)
    left = remaining(profile, used) if profile else None
    f4 = lambda v: format(Decimal(v), ".4f")      # noqa: E731
    return {"owner_reference": owner, "profile": profile, "financial_year": used["financial_year"], "month": used["month"],
            "used": {"financial_year_usd": f4(used["fy_usd"]), "month_usd": f4(used["month_usd"]),
                     "financial_year_inr": f4(used["fy_inr"]), "tcs_paid_inr": f4(used["fy_tcs"]), "transfers": used["transfers"]},
            "remaining": ({"month_usd": f4(left["monthly_usd"]), "financial_year_usd": f4(left["annual_usd"])} if left else None),
            "limits": {"annual_cap_usd": str(config.LRS_ANNUAL_CAP_USD),
                       "tiers": {str(t): {"monthly_usd": str(v[0]), "annual_usd": str(v[1])} for t, v in config.LRS_TIER_LIMITS_USD.items()},
                       "tcs_threshold_inr": str(config.TCS_LRS_THRESHOLD_INR), "tcs_rate": str(config.TCS_LRS_RATE)}}


def get_receipt(db, journal_id):
    r = db.execute(text("SELECT receipt_number, document, document_sha256, created_at, owner_reference FROM remittance_receipts WHERE journal_id = :j"),
                   {"j": journal_id}).first()
    if r is None:
        raise not_found("RECEIPT_NOT_FOUND", "No remittance receipt exists for this transaction.")
    return {"receipt_number": r[0], "document": r[1], "sha256": r[2], "issued_at": r[3].isoformat()}
