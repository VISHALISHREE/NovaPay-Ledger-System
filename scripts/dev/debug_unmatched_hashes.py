import hashlib
import json

from decimal import Decimal
from datetime import datetime, date
from uuid import UUID

from sqlalchemy import select

from src.database import SessionLocal
from src.models.ledger import LedgerEntry, JournalTransaction


def legacy_normalize(value):
    if isinstance(value, Decimal):
        return format(value, "f")

    if isinstance(value, (datetime, date)):
        return value.isoformat()

    if isinstance(value, UUID):
        return str(value)

    return value


def legacy_hash(entry_data, previous_hash):
    payload = {
        "entry_data": {
            key: legacy_normalize(value)
            for key, value in entry_data.items()
        },
        "previous_hash": previous_hash,
    }

    serialized = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
    )

    return hashlib.sha256(
        serialized.encode("utf-8")
    ).hexdigest()


db = SessionLocal()

try:
    positions = [
        623, 624, 625, 626, 631, 632, 637, 638,
        643, 644, 675, 676, 677, 678, 683, 684,
        689, 690, 695, 696
    ]

    for position in positions:
        entry = db.execute(
            select(LedgerEntry).where(
                LedgerEntry.chain_position == position
            )
        ).scalar_one()

        journal = db.execute(
            select(JournalTransaction).where(
                JournalTransaction.journal_id == entry.journal_id
            )
        ).scalar_one()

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

        matches = []

        for scale in range(5):
            data["amount"] = entry.amount.quantize(
                Decimal("1").scaleb(-scale)
            )

            if legacy_hash(data, entry.previous_hash) == entry.entry_hash:
                matches.append(f"decimal scale {scale}")

        print(
            f"Position {position}: "
            f"{journal.transaction_type} | "
            f"{matches or 'NO MATCH'}"
        )

finally:
    db.close()
