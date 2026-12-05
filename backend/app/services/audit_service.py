import hashlib
import json

from decimal import Decimal
from datetime import datetime, date
from uuid import UUID

from sqlalchemy import select

from app.models.ledger import LedgerEntry, LedgerChainState
from app.utils.hash_chain import calculate_hash


def calculate_legacy_hash(entry_data, previous_hash):
    """Reproduce the original hash using its original Decimal scale."""

    def legacy_normalize(value):
        if isinstance(value, Decimal):
            return format(value, "f")

        if isinstance(value, (datetime, date)):
            return value.isoformat()

        if isinstance(value, UUID):
            return str(value)

        return value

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


def verify_ledger_integrity(db):

    errors = []

    entries = db.execute(
        select(LedgerEntry).order_by(
            LedgerEntry.chain_position.asc()
        )
    ).scalars().all()

    chain_state = db.execute(
        select(LedgerChainState).where(
            LedgerChainState.id == 1
        )
    ).scalar_one_or_none()

    if chain_state is None:
        return {
            "status": "FAILED",
            "total_entries": len(entries),
            "verified_entries": 0,
            "failed_checks": 1,
            "errors": [{
                "type": "MISSING_CHAIN_STATE",
                "message": "Ledger chain state record is missing.",
            }],
        }

    expected_previous_hash = None
    previous_position = 0
    verified_entries = 0

    verification_formats = {
        "CANONICAL": 0,
        "LEGACY_SCALE_0": 0,
        "LEGACY_SCALE_1": 0,
        "LEGACY_SCALE_2": 0,
        "LEGACY_SCALE_3": 0,
        "LEGACY_SCALE_4": 0,
    }

    for entry in entries:

        position = entry.chain_position

        if position != previous_position + 1:
            errors.append({
                "type": "INVALID_CHAIN_POSITION",
                "chain_position": position,
                "message": "Chain positions are not consecutive.",
            })

        previous_position = position

        if entry.previous_hash != expected_previous_hash:
            errors.append({
                "type": "BROKEN_HASH_LINK",
                "chain_position": position,
                "message": "Previous hash does not match the expected hash.",
            })

        entry_data = {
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

        matched_format = None

        # First check the current canonical four-decimal format.
        calculated_hash = calculate_hash(
            entry_data,
            expected_previous_hash,
        )

        if calculated_hash == entry.entry_hash:
            matched_format = "CANONICAL"

        else:
            # Historical compatibility:
            # Try the original Decimal scales from 0 to 4.
            original_amount = entry.amount

            for scale in range(5):

                historical_amount = original_amount.quantize(
                    Decimal("1").scaleb(-scale)
                )

                entry_data["amount"] = historical_amount

                historical_hash = calculate_legacy_hash(
                    entry_data,
                    expected_previous_hash,
                )

                if historical_hash == entry.entry_hash:
                    matched_format = f"LEGACY_SCALE_{scale}"
                    break

        if matched_format is None:
            errors.append({
                "type": "HASH_MISMATCH",
                "chain_position": position,
                "message": "Stored hash does not match any supported hash format.",
            })

        elif entry.previous_hash == expected_previous_hash:
            verified_entries += 1
            verification_formats[matched_format] += 1

        # Always continue from the stored hash.
        # Never replace historical hashes with recalculated hashes.
        expected_previous_hash = entry.entry_hash

    actual_last_position = entries[-1].chain_position if entries else 0
    actual_last_hash = entries[-1].entry_hash if entries else None

    if chain_state.last_position != actual_last_position:
        errors.append({
            "type": "CHAIN_POSITION_MISMATCH",
            "message": "Chain state position does not match the ledger.",
        })

    if chain_state.last_hash != actual_last_hash:
        errors.append({
            "type": "CHAIN_HEAD_MISMATCH",
            "message": "Chain state hash does not match the final ledger entry.",
        })

    return {
        "status": "VERIFIED" if not errors else "FAILED",
        "total_entries": len(entries),
        "verified_entries": verified_entries,
        "failed_checks": len(errors),
        "last_position": actual_last_position,
        "last_hash": actual_last_hash,
        "verification_formats": verification_formats,
        "errors": errors,
    }