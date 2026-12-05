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
