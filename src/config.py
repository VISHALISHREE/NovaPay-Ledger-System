"""Business-policy configuration.

The specification gives validation *categories* (daily limits, fee schedules)
but not numeric values, so every number here is an overridable policy default,
read from the environment. Handlers read these at call time.
"""

import os
from decimal import Decimal


def _decimal(name: str, default: str) -> Decimal:
    return Decimal(os.getenv(name, default))


MAX_DEPOSIT_PER_TXN = _decimal("NOVAPAY_MAX_DEPOSIT_PER_TXN", "500000")
DAILY_DEPOSIT_LIMIT = _decimal("NOVAPAY_DAILY_DEPOSIT_LIMIT", "1000000")
MAX_WITHDRAWAL_PER_TXN = _decimal("NOVAPAY_MAX_WITHDRAWAL_PER_TXN", "200000")
DAILY_WITHDRAWAL_LIMIT = _decimal("NOVAPAY_DAILY_WITHDRAWAL_LIMIT", "500000")
MAX_P2P_PER_TXN = _decimal("NOVAPAY_MAX_P2P_PER_TXN", "100000")

# Fraction of the transfer amount charged to the sender (0 = free).
P2P_FEE_RATE = _decimal("NOVAPAY_P2P_FEE_RATE", "0")

IDEMPOTENCY_TTL_HOURS = int(os.getenv("NOVAPAY_IDEMPOTENCY_TTL_HOURS", "24"))

# Gateway response codes treated as "approved" for card deposits.
APPROVED_GATEWAY_CODES = ("00",)

# Actors with these prefixes may act on any customer's wallet.
PRIVILEGED_ACTOR_PREFIXES = ("ADMIN", "SYSTEM")

# Admission gate for POST /transactions. Must satisfy
# 2 * MAX_CONCURRENT_TRANSACTIONS <= DB pool size + overflow (default 50).
MAX_CONCURRENT_TRANSACTIONS = int(
    os.getenv("NOVAPAY_MAX_CONCURRENT_TRANSACTIONS", "20")
)

# ---- Types 5-14, 18-21 policy defaults (the spec gives categories, not rates)
MAX_MERCHANT_PAYMENT_PER_TXN = _decimal("NOVAPAY_MAX_MERCHANT_PAYMENT", "200000")
MERCHANT_FEE_RATE = _decimal("NOVAPAY_MERCHANT_FEE_RATE", "0.02")  # spec A5.1 example: 20 on 1,000
MERCHANT_TCS_RATE = _decimal("NOVAPAY_MERCHANT_TCS_RATE", "0")
BLOCKED_MCCS = tuple(os.getenv("NOVAPAY_BLOCKED_MCCS", "7995").split(","))

SAVINGS_INTEREST_RATE = _decimal("NOVAPAY_SAVINGS_INTEREST_RATE", "0.04")  # annual
MIN_INTEREST_BALANCE = _decimal("NOVAPAY_MIN_INTEREST_BALANCE", "1000")
TDS_RATE = _decimal("NOVAPAY_TDS_RATE", "0.10")
TDS_RATE_NO_PAN = _decimal("NOVAPAY_TDS_RATE_NO_PAN", "0.20")

MONTHLY_MAINTENANCE_FEE = _decimal("NOVAPAY_MONTHLY_FEE", "50")
MAINTENANCE_FEE_WAIVER_BALANCE = _decimal("NOVAPAY_FEE_WAIVER_BALANCE", "10000")

MIN_CREDIT_SCORE = int(os.getenv("NOVAPAY_MIN_CREDIT_SCORE", "650"))
MAX_LOAN_PRINCIPAL = _decimal("NOVAPAY_MAX_LOAN_PRINCIPAL", "1000000")
LOAN_PROCESSING_FEE_RATE = _decimal("NOVAPAY_LOAN_PROCESSING_FEE_RATE", "0.01")
LOAN_LATE_PENALTY_RATE = _decimal("NOVAPAY_LOAN_LATE_PENALTY_RATE", "0.02")  # of EMI

CHARGEBACK_FEE = _decimal("NOVAPAY_CHARGEBACK_FEE", "0")

REWARD_POINT_VALUE = _decimal("NOVAPAY_REWARD_POINT_VALUE", "0.25")  # currency per point
MIN_REDEMPTION_POINTS = int(os.getenv("NOVAPAY_MIN_REDEMPTION_POINTS", "100"))

# ---- Refunds (types 16/17)
REFUND_WINDOW_DAYS = int(os.getenv("NOVAPAY_REFUND_WINDOW_DAYS", "30"))
# PROPORTIONAL | FULL | NONE  (spec A5.2). Overridable per request.
REFUND_FEE_POLICY = os.getenv("NOVAPAY_REFUND_FEE_POLICY", "PROPORTIONAL")

# ---- FX (type 15, spec A3)
FX_MARKUP_RATE = _decimal("NOVAPAY_FX_MARKUP_RATE", "0.005")        # spec example: 0.5%
FX_MAX_RATE_AGE_MINUTES = int(os.getenv("NOVAPAY_FX_MAX_RATE_AGE_MINUTES", "60"))
FX_MAX_CONVERSION_INR_EQUIV = _decimal("NOVAPAY_FX_MAX_CONVERSION_INR", "2500000")
BASE_CURRENCY = "INR"

# --- Stage 6: audit ---------------------------------------------------------
AUDIT_ROUND_AMOUNT_MIN = os.getenv("NOVAPAY_AUDIT_ROUND_AMOUNT_MIN", "100000")
AUDIT_ROUND_AMOUNT_UNIT = os.getenv("NOVAPAY_AUDIT_ROUND_AMOUNT_UNIT", "10000")

# --- Stage 8: deployment / security ----------------------------------------
ENVIRONMENT = os.getenv("NOVAPAY_ENV", "development").lower()
AUTH_MODE = os.getenv("NOVAPAY_AUTH_MODE", "header").lower()          # header | jwt
TRUST_GATEWAY_HEADERS = os.getenv("NOVAPAY_TRUST_GATEWAY_HEADERS", "false").lower() == "true"
JWT_SECRET = os.getenv("NOVAPAY_JWT_SECRET", "")
JWT_ISSUER = os.getenv("NOVAPAY_JWT_ISSUER", "")
JWT_AUDIENCE = os.getenv("NOVAPAY_JWT_AUDIENCE", "")
JWT_ADMIN_ROLE = os.getenv("NOVAPAY_JWT_ADMIN_ROLE", "ledger-admin")
JWT_SYSTEM_ROLE = os.getenv("NOVAPAY_JWT_SYSTEM_ROLE", "ledger-system")
JWT_LEEWAY_SECONDS = int(os.getenv("NOVAPAY_JWT_LEEWAY_SECONDS", "30"))
CORS_ORIGINS = [o.strip() for o in os.getenv("NOVAPAY_CORS_ORIGINS", "").split(",") if o.strip()]
ENABLE_DOCS = os.getenv("NOVAPAY_ENABLE_DOCS", "").lower()            # "", true, false

# --- P1 Step 2 Stage 4: scheduler (ADR-008 Decision 3) -----------------------
# Nothing is scheduled unless named here. Times are UTC "HH:MM", overridable per job with
# NOVAPAY_SCHEDULE_<JOB_NAME>_AT. Retry/backoff apply to failed runs of the same (job, UTC date).
SCHEDULER_ENABLED_JOBS = tuple(j.strip() for j in os.getenv("NOVAPAY_SCHEDULER_JOBS", "").split(",") if j.strip())
SCHEDULER_POLL_SECONDS = int(os.getenv("NOVAPAY_SCHEDULER_POLL_SECONDS", "30"))
SCHEDULER_MAX_ATTEMPTS = int(os.getenv("NOVAPAY_SCHEDULER_MAX_ATTEMPTS", "5"))
SCHEDULER_BACKOFF_BASE_SECONDS = int(os.getenv("NOVAPAY_SCHEDULER_BACKOFF_BASE_SECONDS", "60"))
SCHEDULER_BACKOFF_CAP_SECONDS = int(os.getenv("NOVAPAY_SCHEDULER_BACKOFF_CAP_SECONDS", "3600"))
SCHEDULER_STALE_AFTER_SECONDS = int(os.getenv("NOVAPAY_SCHEDULER_STALE_AFTER_SECONDS", "900"))


# --- Phase 1 (spec A10 resilience, A9.3 cleanup, A6.3 anomaly heuristics) --------------------------------
# HTTP 429 (spec A10.1): per-identity token bucket. 0 disables. In-process (per worker); a gateway limiter is
# still recommended in front of the service.
RATE_LIMIT_PER_MINUTE = int(os.getenv("NOVAPAY_RATE_LIMIT_PER_MINUTE", "3000"))
RATE_LIMIT_BURST = int(os.getenv("NOVAPAY_RATE_LIMIT_BURST", "500"))

# Read-only degradation mode (spec A10.5). The database setting `system_settings.mode` is authoritative; this
# variable forces the mode at start-up regardless of the database (e.g. during a maintenance window).
FORCE_READ_ONLY = os.getenv("NOVAPAY_READ_ONLY", "false").lower() == "true"
MODE_CACHE_SECONDS = float(os.getenv("NOVAPAY_MODE_CACHE_SECONDS", "1"))

# Circuit breakers (spec A10.4 example values) for the three external dependencies.
BREAKER_FAILURE_THRESHOLD = int(os.getenv("NOVAPAY_BREAKER_FAILURE_THRESHOLD", "5"))
BREAKER_WINDOW_SECONDS = int(os.getenv("NOVAPAY_BREAKER_WINDOW_SECONDS", "60"))
BREAKER_COOLDOWN_SECONDS = int(os.getenv("NOVAPAY_BREAKER_COOLDOWN_SECONDS", "30"))

# Payment retry queue / dead-letter queue (spec A10.5)
GATEWAY_RETRY_MAX_ATTEMPTS = int(os.getenv("NOVAPAY_GATEWAY_RETRY_MAX_ATTEMPTS", "5"))
GATEWAY_RETRY_BACKOFF_SECONDS = int(os.getenv("NOVAPAY_GATEWAY_RETRY_BACKOFF_SECONDS", "30"))

# FX provider fallback (spec A10.5): a cached rate older than the normal validity window may be used only while the
# provider is degraded, only up to this age, and always with a wider spread and an explicit warning.
FX_FALLBACK_MAX_AGE_HOURS = int(os.getenv("NOVAPAY_FX_FALLBACK_MAX_AGE_HOURS", "24"))
FX_FALLBACK_EXTRA_SPREAD = _decimal("NOVAPAY_FX_FALLBACK_EXTRA_SPREAD", "0.01")   # added to FX_MARKUP_RATE

# Stale PROCESSING idempotency keys (spec A9.3): older than this many seconds are marked FAILED by the cleanup job.
STALE_PROCESSING_SECONDS = int(os.getenv("NOVAPAY_STALE_PROCESSING_SECONDS", "300"))

# Anomaly heuristics (spec A6.3 / Part C case study 3). Business hours are evaluated in this timezone.
BUSINESS_TZ = os.getenv("NOVAPAY_BUSINESS_TZ", "Asia/Kolkata")
BUSINESS_HOURS_START = int(os.getenv("NOVAPAY_BUSINESS_HOURS_START", "6"))    # inclusive hour 0-23
BUSINESS_HOURS_END = int(os.getenv("NOVAPAY_BUSINESS_HOURS_END", "23"))       # exclusive hour 1-24
UNUSUAL_ACCOUNT_QUIET_DAYS = int(os.getenv("NOVAPAY_UNUSUAL_ACCOUNT_QUIET_DAYS", "90"))

# --- Phase 1 / Part B scenario 3 (loan overdue catch-up): penalty = simple interest on the overdue EMI at this annual rate
# for the days overdue (spec B6 scenario 3: "simple interest at 2% p.a. (penalty rate) on the overdue EMI amounts").
LOAN_PENALTY_ANNUAL_RATE = _decimal("NOVAPAY_LOAN_PENALTY_ANNUAL_RATE", "0.02")

# --- Phase 1 / Part B scenario 2 (cross-border remittance under LRS). The specification gives the Tier-2 limits and the TCS
# rule; every number is an overridable policy default.
INTERNATIONAL_TRANSFER_FEE = _decimal("NOVAPAY_INTERNATIONAL_TRANSFER_FEE", "50")          # INR per remittance (scenario: INR 50)
LRS_ANNUAL_CAP_USD = _decimal("NOVAPAY_LRS_ANNUAL_CAP_USD", "250000")                      # RBI cap per financial year
LRS_TIER_LIMITS_USD = {                                                                    # tier -> (per month, per financial year)
    2: (_decimal("NOVAPAY_LRS_TIER2_MONTHLY_USD", "500"), _decimal("NOVAPAY_LRS_TIER2_ANNUAL_USD", "2500")),
    3: (_decimal("NOVAPAY_LRS_TIER3_MONTHLY_USD", "10000"), _decimal("NOVAPAY_LRS_TIER3_ANNUAL_USD", "250000")),
}
LRS_MIN_TIER = 2
TCS_LRS_THRESHOLD_INR = _decimal("NOVAPAY_TCS_LRS_THRESHOLD_INR", "700000")                # INR 7 lakh per financial year
TCS_LRS_RATE = _decimal("NOVAPAY_TCS_LRS_RATE", "0.05")                                    # Section 206C(1G)

# --- Phase 1 / Part B scenario 1 (merchant settlement): the platform fee and GST deducted from the SETTLEMENT amount
# (separate from the customer-side fee charged at payment time).
SETTLEMENT_FEE_RATE = _decimal("NOVAPAY_SETTLEMENT_FEE_RATE", "0.005")        # 0.5% of the gross payments settled
SETTLEMENT_GST_RATE = _decimal("NOVAPAY_SETTLEMENT_GST_RATE", "0.18")         # GST on the fee

# Refund-ratio circuit breaker (Part C, case study 4): halt refunds when refunds/payments in the window exceed the ratio.
REFUND_BREAKER_ENABLED = os.getenv("NOVAPAY_REFUND_BREAKER_ENABLED", "true").lower() == "true"
REFUND_BREAKER_RATIO = _decimal("NOVAPAY_REFUND_BREAKER_RATIO", "0.75")
REFUND_BREAKER_WINDOW_MINUTES = int(os.getenv("NOVAPAY_REFUND_BREAKER_WINDOW_MINUTES", "60"))
REFUND_BREAKER_MIN_PAYMENTS = int(os.getenv("NOVAPAY_REFUND_BREAKER_MIN_PAYMENTS", "50"))
REFUND_BREAKER_RETRY_AFTER = int(os.getenv("NOVAPAY_REFUND_BREAKER_RETRY_AFTER", "300"))

# FX rounding monitor and liquidity early warning (Part C, case studies 2 and 5)
FX_ROUNDING_ALERT_THRESHOLD = _decimal("NOVAPAY_FX_ROUNDING_ALERT_THRESHOLD", "1.0000")   # daily |sum of residues| in the target currency
LIQUIDITY_CACHE_SECONDS = float(os.getenv("NOVAPAY_LIQUIDITY_CACHE_SECONDS", "2"))
LIQUIDITY_MIN_OUTFLOW = _decimal("NOVAPAY_LIQUIDITY_MIN_OUTFLOW", "10000")
LIQUIDITY_RUN_FRACTION = _decimal("NOVAPAY_LIQUIDITY_RUN_FRACTION", "0.40")
LIQUIDITY_WARN_1H = _decimal("NOVAPAY_LIQUIDITY_WARN_1H", "3")
LIQUIDITY_WARN_4H = _decimal("NOVAPAY_LIQUIDITY_WARN_4H", "2")
LIQUIDITY_WARN_24H = _decimal("NOVAPAY_LIQUIDITY_WARN_24H", "1.5")
LIQUIDITY_CRIT_1H = _decimal("NOVAPAY_LIQUIDITY_CRIT_1H", "5")
LIQUIDITY_CRIT_4H = _decimal("NOVAPAY_LIQUIDITY_CRIT_4H", "4")
LIQUIDITY_CRIT_24H = _decimal("NOVAPAY_LIQUIDITY_CRIT_24H", "3")
LIQUIDITY_CHECK_SECONDS = int(os.getenv("NOVAPAY_LIQUIDITY_CHECK_SECONDS", "60"))

# Regulatory ledger export (Part C case studies 3 and 5)
EXPORT_MAX_ENTRIES = int(os.getenv("NOVAPAY_EXPORT_MAX_ENTRIES", "250000"))
EXPORT_SIGNING_KEY = os.getenv("NOVAPAY_EXPORT_SIGNING_KEY") or None      # shared secret; unsigned exports when unset
EXPORT_SIGNING_KEY_ID = os.getenv("NOVAPAY_EXPORT_SIGNING_KEY_ID", "default")

# Journal-entry standardisation (Part C case study 1): off | warn | enforce
POSTING_STANDARDS_MODE = os.getenv("NOVAPAY_POSTING_STANDARDS", "enforce").lower()

# Third-party balance confirmations (Part C case study 3): pinned per-custodian keys, JSON {"custodian": {"key_id": "secret"}}
CONFIRMATION_KEYS_JSON = os.getenv("NOVAPAY_CONFIRMATION_KEYS", "{}")
CONFIRMATION_LARGE_THRESHOLD = _decimal("NOVAPAY_CONFIRMATION_LARGE_THRESHOLD", "1000000")
