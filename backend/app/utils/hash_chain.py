import hashlib
import json

from decimal import Decimal
from datetime import datetime, date
from uuid import UUID


def normalize_value(value):
    """Convert values into deterministic JSON-compatible values."""

    if isinstance(value, Decimal):
        # Canonical monetary representation: exactly 4 decimal places.
        return format(value.quantize(Decimal("0.0001")), ".4f")

    if isinstance(value, (datetime, date)):
        return value.isoformat()

    if isinstance(value, UUID):
        return str(value)

    if isinstance(value, dict):
        return {
            str(key): normalize_value(item)
            for key, item in value.items()
        }

    if isinstance(value, (list, tuple)):
        return [normalize_value(item) for item in value]

    return value


def calculate_hash(entry_data, previous_hash=None):
    """
    Generate deterministic SHA-256 hash for a ledger entry.
    """

    payload = {
        "entry_data": {
            key: normalize_value(value)
            for key, value in entry_data.items()
        },
        "previous_hash": previous_hash,
    }

    serialized_data = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
    )

    return hashlib.sha256(
        serialized_data.encode("utf-8")
    ).hexdigest()