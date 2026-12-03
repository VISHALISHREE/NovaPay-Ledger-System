import hashlib
import json
from decimal import Decimal
from datetime import datetime, date
from uuid import UUID


def normalize_value(value):
    """Convert values into deterministic JSON-compatible values."""

    if isinstance(value, Decimal):
        return format(value, "f")

    if isinstance(value, (datetime, date)):
        return value.isoformat()

    if isinstance(value, UUID):
        return str(value)

    return value


def calculate_hash(entry_data, previous_hash=None):
    """
    Generate SHA-256 hash for a ledger entry.

    The hash depends on:
    1. Ledger entry data
    2. Previous entry hash
    """

    payload = {
        "entry_data": {
            key: normalize_value(value)
            for key, value in entry_data.items()
        },
        "previous_hash": previous_hash
    }

    serialized_data = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":")
    )

    return hashlib.sha256(
        serialized_data.encode("utf-8")
    ).hexdigest()