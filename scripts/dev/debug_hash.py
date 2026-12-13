from decimal import Decimal

from sqlalchemy import select

from src.database import SessionLocal
from src.models.ledger import LedgerEntry
from src.utils.hash_chain import calculate_hash

db = SessionLocal()

try:
    previous = db.execute(
        select(LedgerEntry).where(
            LedgerEntry.chain_position == 622
        )
    ).scalar_one()

    entry = db.execute(
        select(LedgerEntry).where(
            LedgerEntry.chain_position == 623
        )
    ).scalar_one()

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

    print("Stored hash:", entry.entry_hash)
    print("\nTesting possible original decimal representations:")

    for amount in [
        Decimal("50"),
        Decimal("50.0"),
        Decimal("50.00"),
        Decimal("50.000"),
        Decimal("50.0000"),
    ]:
        entry_data["amount"] = amount

        calculated = calculate_hash(
            entry_data,
            previous.entry_hash
        )

        print(
            f"{amount!r:20} "
            f"Match: {calculated == entry.entry_hash}"
        )

finally:
    db.close()
