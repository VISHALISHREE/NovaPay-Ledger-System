import hashlib
import json
from decimal import Decimal
from datetime import datetime, date
from uuid import UUID
from collections import Counter

from sqlalchemy import select

from app.database import SessionLocal
from app.models.ledger import LedgerEntry


def legacy_normalize(value):
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, UUID):
        return str(value)
    return value


def legacy_hash(data, previous_hash):
    payload = {
        "entry_data": {
            key: legacy_normalize(value)
            for key, value in data.items()
        },
        "previous_hash": previous_hash,
    }

    serialized = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
    )

    return hashlib.sha256(serialized.encode()).hexdigest()


db = SessionLocal()

try:
    entries = db.execute(
        select(LedgerEntry)
        .where(LedgerEntry.chain_position >= 623)
        .order_by(LedgerEntry.chain_position)
    ).scalars().all()

    matched = 0
    unmatched = []
    scales = Counter()

    for entry in entries:
        data = {
            "journal_id": str(entry.journal_id),
            "account_id": int(entry.account_id),
            "entry_type": entry.entry_type,
            "amount": entry.amount,
            "currency": entry.currency.strip(),
            "effective_date": entry.effective_date,
            "created_by": entry.created_by,
            "reference_type": entry.reference_type,
            "reference_id": entry.reference_id,
            "narrative": entry.narrative,
            "metadata": entry.entry_metadata,
            "idempotency_key": entry.idempotency_key,
        }

        found = False

        for scale in range(5):
            data["amount"] = entry.amount.quantize(
                Decimal("1").scaleb(-scale)
            )

            if legacy_hash(data, entry.previous_hash) == entry.entry_hash:
                matched += 1
                scales[scale] += 1
                found = True
                break

        if not found:
            unmatched.append(entry.chain_position)

    print("Total examined:", len(entries))
    print("Hashes reproduced:", matched)
    print("Unmatched:", len(unmatched))
    print("Decimal scale distribution:", dict(scales))
    print("Unmatched positions:", unmatched[:30])

finally:
    db.close()
