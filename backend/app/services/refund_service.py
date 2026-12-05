from decimal import Decimal, InvalidOperation

from sqlalchemy import select, func

from app.models.ledger import (
    JournalTransaction,
    LedgerEntry,
    FinancialAccount,
)

from app.services.ledger_service import post_transaction


class RefundError(Exception):
    """Raised when a refund cannot be processed."""
    pass


def refund_transaction(
    db,
    original_journal_id,
    amount,
    idempotency_key,
    created_by,
    reason=None,
):
    try:
        # --------------------------------------------------
        # 1. Validate refund amount
        # --------------------------------------------------

        try:
            refund_amount = Decimal(str(amount))
        except (InvalidOperation, TypeError, ValueError):
            raise RefundError("Invalid refund amount.")

        if not refund_amount.is_finite() or refund_amount <= 0:
            raise RefundError(
                "Refund amount must be positive and finite."
            )

        if refund_amount.as_tuple().exponent < -4:
            raise RefundError(
                "Refund amount cannot exceed four decimal places."
            )

        # --------------------------------------------------
        # 2. Lock original transaction
        # --------------------------------------------------

        original = db.execute(
            select(JournalTransaction)
            .where(
                JournalTransaction.journal_id == original_journal_id
            )
            .with_for_update()
        ).scalar_one_or_none()

        if original is None:
            raise RefundError("Original transaction does not exist.")

        if original.status != "POSTED":
            raise RefundError(
                "Only POSTED transactions can be refunded."
            )

        if original.transaction_type != "P2P_TRANSFER":
            raise RefundError(
                "Only P2P transfers are supported by this refund service."
            )

        # --------------------------------------------------
        # 3. Retrieve original ledger entries
        # --------------------------------------------------

        original_entries = db.execute(
            select(LedgerEntry)
            .where(
                LedgerEntry.journal_id == original.journal_id
            )
            .order_by(LedgerEntry.chain_position)
        ).scalars().all()

        if len(original_entries) < 2:
            raise RefundError(
                "Original transaction has invalid ledger entries."
            )

        account_ids = list({
            entry.account_id for entry in original_entries
        })

        accounts = db.execute(
            select(FinancialAccount).where(
                FinancialAccount.id.in_(account_ids)
            )
        ).scalars().all()

        account_map = {
            account.id: account for account in accounts
        }

        # --------------------------------------------------
        # 4. Identify sender and receiver
        # --------------------------------------------------

        customer_entries = [
            entry
            for entry in original_entries
            if (
                entry.account_id in account_map
                and account_map[entry.account_id].owner_reference
                != "NOVAPAY_SYSTEM"
            )
        ]

        sender_entries = [
            entry for entry in customer_entries
            if entry.entry_type == "CREDIT"
        ]

        receiver_entries = [
            entry for entry in customer_entries
            if entry.entry_type == "DEBIT"
        ]

        if len(sender_entries) != 1 or len(receiver_entries) != 1:
            raise RefundError(
                "Refund requires exactly one sender and one receiver wallet."
            )

        sender_entry = sender_entries[0]
        receiver_entry = receiver_entries[0]

        if (
            sender_entry.currency.strip().upper()
            != receiver_entry.currency.strip().upper()
        ):
            raise RefundError(
                "Cross-currency refunds are not supported."
            )

        original_amount = Decimal(str(receiver_entry.amount))

        if Decimal(str(sender_entry.amount)) != original_amount:
            raise RefundError(
                "Transfers with unequal sender and receiver amounts "
                "are not supported by this refund service."
            )

        sender_id = sender_entry.account_id
        receiver_id = receiver_entry.account_id
        currency = receiver_entry.currency.strip().upper()

        # --------------------------------------------------
        # 5. Construct refund entries
        # --------------------------------------------------

        refund_entries = [
            {
                "account_id": sender_id,
                "entry_type": "DEBIT",
                "amount": str(refund_amount),
                "currency": currency,
                "reference_type": "REFUND",
                "reference_id": original.journal_id,
                "narrative": (
                    f"Refund of journal {original.journal_id}"
                ),
                "metadata": {
                    "original_journal_id": str(original.journal_id),
                    "refund_reason": reason or "Customer refund",
                },
            },
            {
                "account_id": receiver_id,
                "entry_type": "CREDIT",
                "amount": str(refund_amount),
                "currency": currency,
                "reference_type": "REFUND",
                "reference_id": original.journal_id,
                "narrative": (
                    f"Refund of journal {original.journal_id}"
                ),
                "metadata": {
                    "original_journal_id": str(original.journal_id),
                    "refund_reason": reason or "Customer refund",
                },
            },
        ]

        description = (
            f"Refund of P2P transfer {original.journal_id}: "
            f"{reason or 'No reason provided'}"
        )

        # --------------------------------------------------
        # 6. Handle idempotent retries
        # --------------------------------------------------

        existing_request = db.execute(
            select(JournalTransaction).where(
                JournalTransaction.idempotency_key == idempotency_key
            )
        ).scalar_one_or_none()

        if existing_request:
            if existing_request.transaction_type != "REFUND":
                raise RefundError(
                    "Idempotency key belongs to another transaction type."
                )

            return post_transaction(
                db=db,
                transaction_type="REFUND",
                idempotency_key=idempotency_key,
                entries=refund_entries,
                created_by=created_by,
                description=description,
                reference_id=original.journal_id,
            )

        # --------------------------------------------------
        # 7. Prevent refunds after a full reversal
        # --------------------------------------------------

        existing_reversal = db.execute(
            select(JournalTransaction).where(
                JournalTransaction.transaction_type == "REVERSAL",
                JournalTransaction.reference_id == original.journal_id,
                JournalTransaction.status == "POSTED",
            )
        ).scalar_one_or_none()

        if existing_reversal:
            raise RefundError(
                "A reversed transaction cannot be refunded."
            )

        # --------------------------------------------------
        # 8. Calculate previous refunds
        # --------------------------------------------------

        refunded_amount = db.execute(
            select(
                func.coalesce(func.sum(LedgerEntry.amount), 0)
            )
            .join(
                JournalTransaction,
                LedgerEntry.journal_id
                == JournalTransaction.journal_id,
            )
            .where(
                JournalTransaction.transaction_type == "REFUND",
                JournalTransaction.reference_id == original.journal_id,
                JournalTransaction.status == "POSTED",
                LedgerEntry.account_id == receiver_id,
                LedgerEntry.entry_type == "CREDIT",
            )
        ).scalar_one()

        refunded_amount = Decimal(str(refunded_amount))

        remaining_amount = original_amount - refunded_amount

        if refund_amount > remaining_amount:
            raise RefundError(
                f"Refund exceeds remaining refundable amount: "
                f"{remaining_amount}"
            )

        # --------------------------------------------------
        # 9. Post refund through normal ledger service
        # --------------------------------------------------

        return post_transaction(
            db=db,
            transaction_type="REFUND",
            idempotency_key=idempotency_key,
            entries=refund_entries,
            created_by=created_by,
            description=description,
            reference_id=original.journal_id,
        )

    except Exception:
        db.rollback()
        raise
    