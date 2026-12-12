from sqlalchemy import select

from app.models.ledger import (
    JournalTransaction,
    LedgerEntry,
)

from app.services.account_service import lock_accounts
from app.services.ledger_service import (
    post_transaction,
)


class ReversalError(Exception):
    """Raised when a transaction reversal cannot be performed."""
    pass


def reverse_transaction(
    db,
    original_journal_id,
    idempotency_key,
    created_by,
    reason=None,
):
    try:
        # 1. Lock original journal.
        original = db.execute(
            select(JournalTransaction)
            .where(
                JournalTransaction.journal_id == original_journal_id
            )
            .with_for_update()
        ).scalar_one_or_none()

        if original is None:
            raise ReversalError(
                "Original transaction does not exist."
            )

        if original.status != "POSTED":
            raise ReversalError(
                "Only POSTED transactions can be reversed."
            )

        if original.transaction_type == "REVERSAL":
            raise ReversalError(
                "A reversal cannot be reversed directly."
            )

        # 2. Retrieve original entries.
        original_entries = db.execute(
            select(LedgerEntry)
            .where(
                LedgerEntry.journal_id == original.journal_id
            )
            .order_by(LedgerEntry.chain_position)
        ).scalars().all()

        if len(original_entries) < 2:
            raise ReversalError(
                "Original transaction has invalid ledger entries."
            )

        # Lock every involved account BEFORE the guard checks, so a refund or
        # chargeback committing concurrently cannot slip between check and post.
        lock_accounts(db, [entry.account_id for entry in original_entries])

        from app.services.transactions.common import (
            original_payment, returned_principal)
        payment = original_payment(db, original.journal_id)
        if (
            payment
            and payment["payer"] is not None
            and returned_principal(db, original.journal_id, payment["payer"]) > 0
            and not db.execute(select(JournalTransaction.journal_id).where(
                JournalTransaction.idempotency_key == idempotency_key
            )).first()
        ):
            raise ReversalError(
                "Transaction has refunds or chargebacks; a full reversal "
                "would return the money twice."
            )

        # 3. Generate opposite entries.
        reversal_entries = []

        for entry in original_entries:

            opposite_type = (
                "CREDIT"
                if entry.entry_type == "DEBIT"
                else "DEBIT"
            )

            reversal_entries.append({
                "account_id": entry.account_id,
                "entry_type": opposite_type,
                "amount": str(entry.amount),
                "currency": entry.currency.strip(),
                "reference_type": "REVERSAL",
                "reference_id": original.journal_id,
                "narrative": (
                    f"Reversal of journal {original.journal_id}"
                ),
                "metadata": {
                    "original_journal_id": str(original.journal_id),
                    "reversal_reason": reason or "Transaction reversal",
                },
            })

        description = (
            f"Reversal of {original.transaction_type}: "
            f"{reason or 'No reason provided'}"
        )

        # 4. Check whether this idempotency key already exists.
        existing_request = db.execute(
            select(JournalTransaction).where(
                JournalTransaction.idempotency_key == idempotency_key
            )
        ).scalar_one_or_none()

        if existing_request:
            # Normal posting service verifies whether this is
            # an identical retry or a conflicting request.
            return post_transaction(
                db=db,
                transaction_type="REVERSAL",
                idempotency_key=idempotency_key,
                entries=reversal_entries,
                created_by=created_by,
                description=description,
                reference_id=original.journal_id,
            )

        # 5. Prevent a second reversal with another key.
        existing_reversal = db.execute(
            select(JournalTransaction).where(
                JournalTransaction.transaction_type == "REVERSAL",
                JournalTransaction.reference_id == original.journal_id,
                JournalTransaction.status == "POSTED",
            )
        ).scalar_one_or_none()

        if existing_reversal:
            raise ReversalError(
                "This transaction has already been reversed."
            )

        # 6. Post reversal through the normal ledger service (reversals row + lifecycle recorded in the same transaction).
        from app.services.transactions.refunds import record_reversal
        return post_transaction(
            db=db,
            transaction_type="REVERSAL",
            idempotency_key=idempotency_key,
            entries=reversal_entries,
            created_by=created_by,
            description=description,
            reference_id=original.journal_id,
            before_commit=lambda d, jid: record_reversal(d, original.journal_id, jid, reason),
        )

    except Exception:
        db.rollback()
        raise