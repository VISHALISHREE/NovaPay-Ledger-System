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

