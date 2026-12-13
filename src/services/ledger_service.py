from decimal import Decimal, InvalidOperation
from collections import defaultdict
from datetime import datetime, timezone
import json

from sqlalchemy import select

from src.middleware.request_context import current_request_id
from src.models.ledger import (
    JournalTransaction,
    LedgerEntry,
    LedgerChainState,
)

from src.services.account_service import (
    lock_accounts,
    AccountValidationError,
)

from src.services.balance_service import (
    apply_snapshot_deltas,
    get_account_balance,
    validate_sufficient_balance,
    InsufficientBalanceError,
)

from src.utils.hash_chain import calculate_hash


# ============================================================
# CUSTOM EXCEPTIONS
# ============================================================

class LedgerValidationError(Exception):
    """Raised when a ledger transaction is invalid."""
    pass


class IdempotencyConflictError(Exception):
    """Raised when an idempotency key is reused with different data."""
    pass


# ============================================================
# JOURNAL VALIDATION
# ============================================================

def validate_entries(entries):
        # Validate metadata before account checks or transaction processing.
    # This prevents invalid metadata from reaching hash generation or JSONB.
    for index, entry in enumerate(entries, start=1):
        metadata = entry.get("metadata", {})

        if not isinstance(metadata, dict):
            raise LedgerValidationError(
                f"Metadata for entry {index} must be a dictionary."
            )

        try:
            json.dumps(
                metadata,
                sort_keys=True,
                separators=(",", ":"),
            )
        except (TypeError, ValueError) as exc:
            raise TypeError(
                f"Metadata for entry {index} is not JSON serializable."
            ) from exc
    """
    Validate journal entries.

    1. At least two entries.
    2. Positive finite amounts.
    3. Maximum four decimal places.
    4. Valid DEBIT/CREDIT types.
    5. Valid three-character currency.
    6. Debits equal credits per currency.
    """

    if len(entries) < 2:
        raise LedgerValidationError(
            "A journal must contain at least two entries."
        )

    totals = defaultdict(
        lambda: {
            "DEBIT": Decimal("0.0000"),
            "CREDIT": Decimal("0.0000"),
        }
    )

    for entry in entries:

        try:
            amount = Decimal(str(entry["amount"]))

        except (InvalidOperation, KeyError, TypeError):
            raise LedgerValidationError(
                "Every entry must contain a valid amount."
            )

        if not amount.is_finite() or amount <= 0:
            raise LedgerValidationError(
                "Entry amount must be positive and finite."
            )

        if amount.as_tuple().exponent < -4:
            raise LedgerValidationError(
                "Amount cannot have more than four decimal places."
            )

        entry_type = entry.get("entry_type")
        currency = entry.get("currency")

        if entry_type not in ("DEBIT", "CREDIT"):
            raise LedgerValidationError(
                "Entry type must be DEBIT or CREDIT."
            )

        if not isinstance(currency, str) or len(currency.strip()) != 3:
            raise LedgerValidationError(
                "Currency must contain exactly three characters."
            )

        currency = currency.strip().upper()

        totals[currency][entry_type] += amount

    for currency, amounts in totals.items():

        if amounts["DEBIT"] != amounts["CREDIT"]:
            raise LedgerValidationError(
                f"Unbalanced {currency} journal."
            )

    return True


# ============================================================
# IDEMPOTENCY VALIDATION
# ============================================================

def verify_existing_transaction(
    db,
    existing,
    transaction_type,
    entries,
    created_by,
    description,
    reference_id=None,
    request_hash=None,
):
    """3
    Verify that a repeated idempotency key represents
    exactly the same transaction.

    When both the stored journal and the caller carry a request hash and they
    differ, the key was used for a different original request (defence in depth
    behind the idempotency layer). A NULL on either side (journals posted before
    migration 026, or internal callers) is not treated as a conflict here; the
    structural comparison below still applies.
    """

    if (
        request_hash is not None
        and existing.request_hash is not None
        and existing.request_hash.strip() != request_hash
    ):
        raise IdempotencyConflictError(
            "Idempotency key was already used with a different request."
        )

    if (
        existing.transaction_type != transaction_type
        or existing.created_by != created_by
        or existing.description != description
        or existing.reference_id != reference_id
    ):
        raise IdempotencyConflictError(
            "Idempotency key was already used with different transaction data."
        )

    stored_entries = db.execute(
        select(LedgerEntry)
        .where(
            LedgerEntry.journal_id == existing.journal_id
        )
        .order_by(LedgerEntry.chain_position)
    ).scalars().all()

    if len(stored_entries) != len(entries):
        raise IdempotencyConflictError(
            "Idempotency key was already used with a different number of entries."
        )

    for stored, requested in zip(stored_entries, entries):

        same_entry = (
            stored.account_id == int(requested["account_id"])
            and stored.entry_type == requested["entry_type"]
            and stored.amount == Decimal(str(requested["amount"]))
            and stored.currency.strip().upper()
                == requested["currency"].strip().upper()
            and stored.reference_type == requested.get("reference_type")
            and stored.reference_id == requested.get("reference_id")
            and stored.narrative == requested.get("narrative")
            and stored.entry_metadata == requested.get("metadata", {})
        )

        if not same_entry:
            raise IdempotencyConflictError(
                "Idempotency key was already used with different entry data."
            )

    return {
        "journal_id": str(existing.journal_id),
        "status": "ALREADY_PROCESSED",
    }


# ============================================================
# TRANSACTION POSTING
# ============================================================

# While an account is CLOSING (closure in progress, Part B scenario 4) only these transaction types may post to it:
# conversion of foreign balances, redemption of points, settlement of a pending refund, and the closure sweep itself.
CLOSING_PERMITTED_TYPES = frozenset({
    "FX_CONVERSION", "REWARD_POINTS_REDEMPTION", "ACCOUNT_CLOSURE_SWEEP", "REFUND_PARTIAL", "REFUND_FULL",
})


def post_transaction(
    db,
    transaction_type,
    idempotency_key,
    entries,
    created_by,
    description=None,
    reference_id=None,
    before_commit=None,
    request_hash=None,
):
    """
    Post a financial transaction atomically.

    request_hash (optional) is the canonical hash of the original API request. It is
    stored on the journal in this same transaction (write-once) so a crash-recovery
    retry can identify the journal by request identity alone.

    before_commit(db, journal_id) runs inside the same database transaction,
    after the entries are written and just before COMMIT, so handlers can make
    related changes (points ledger, account status) that commit or roll back
    together with the journal. It is NOT called for idempotent replays.

    Features:
    - Double-entry validation.
    - Idempotency protection.
    - Account-level row locking.
    - Customer wallet balance validation.
    - Insufficient balance prevention.
    - Global SHA-256 hash chain.
    - Atomic database commit.
    - Automatic rollback on failure.
    """

    # --------------------------------------------------------
    # 1. Validate transaction metadata
    # --------------------------------------------------------

    if not idempotency_key or len(idempotency_key) > 255:
        raise LedgerValidationError(
            "A valid idempotency key is required."
        )

    if not transaction_type or len(transaction_type) > 50:
        raise LedgerValidationError(
            "A valid transaction type is required."
        )

    # A whitespace-only creator would satisfy NOT NULL yet identify nobody
    # (Incident Card 12), so surrounding whitespace is stripped before checking.
    if isinstance(created_by, str):
        created_by = created_by.strip()

    if not created_by or len(created_by) > 100:
        raise LedgerValidationError(
            "A valid created_by value is required."
        )

    validate_entries(entries)

    try:

        # ----------------------------------------------------
        # 2. Initial idempotency check
        # ----------------------------------------------------

        existing = db.execute(
            select(JournalTransaction).where(
                JournalTransaction.idempotency_key == idempotency_key
            )
        ).scalar_one_or_none()

        if existing:

            result = verify_existing_transaction(
                db,
                existing,
                transaction_type,
                entries,
                created_by,
                description,
                reference_id=reference_id,
                request_hash=request_hash,
            )

            db.rollback()
            return result

        # ----------------------------------------------------
        # 3. Lock all involved accounts
        # ----------------------------------------------------

        account_ids = [
            int(entry["account_id"])
            for entry in entries
        ]

        accounts = lock_accounts(
            db,
            account_ids,
        )

        # ----------------------------------------------------
        # 4. Validate account status and currency
        # ----------------------------------------------------

        for entry in entries:

            account_id = int(entry["account_id"])
            currency = entry["currency"].strip().upper()

            account = accounts[account_id]

            if account.status != "ACTIVE" and not (
                    account.status == "CLOSING" and transaction_type in CLOSING_PERMITTED_TYPES):
                raise AccountValidationError(
                    f"Account {account_id} is not active."
                )

            if account.currency.strip().upper() != currency:
                raise AccountValidationError(
                    f"Currency mismatch for account {account_id}."
                )

        # ----------------------------------------------------
        # 5. Validate customer wallet balances
        # ----------------------------------------------------

        # Aggregate all CREDIT entries per customer wallet.
        # CREDIT decreases an asset wallet balance.

        customer_credit_totals = {}

        for entry in entries:

            account_id = int(entry["account_id"])
            account = accounts[account_id]

            is_customer_account = (
                account.owner_reference != "NOVAPAY_SYSTEM"
            )

            if (
                is_customer_account
                and entry["entry_type"] == "CREDIT"
            ):

                amount = Decimal(str(entry["amount"]))

                customer_credit_totals[account_id] = (
                    customer_credit_totals.get(
                        account_id,
                        Decimal("0.0000"),
                    ) + amount
                )

        # Validate the total debit from each wallet.

        for account_id, total_credit in customer_credit_totals.items():

            current_balance = get_account_balance(
                db,
                account_id,
            )

            try:
                validate_sufficient_balance(
                    current_balance,
                    total_credit,
                )
            except InsufficientBalanceError as exc:
                exc.account_id = account_id
                raise

        # ----------------------------------------------------
        # 6. Lock global hash-chain state
        # ----------------------------------------------------

        chain_state = db.execute(
            select(LedgerChainState)
            .where(LedgerChainState.id == 1)
            .with_for_update()
        ).scalar_one_or_none()

        if chain_state is None:
            raise LedgerValidationError(
                "Ledger chain state row with ID 1 is missing."
            )

        previous_hash = chain_state.last_hash

        journal_time = datetime.now(timezone.utc)

        # ----------------------------------------------------
        # 7. Recheck idempotency after acquiring locks
        # ----------------------------------------------------

        existing = db.execute(
            select(JournalTransaction).where(
                JournalTransaction.idempotency_key == idempotency_key
            )
        ).scalar_one_or_none()

        if existing:

            result = verify_existing_transaction(
                db,
                existing,
                transaction_type,
                entries,
                created_by,
                description,
                reference_id=reference_id,
                request_hash=request_hash,
            )

            db.rollback()
            return result

        # ----------------------------------------------------
        # 8. Create journal transaction
        # ----------------------------------------------------

        journal = JournalTransaction(
    transaction_type=transaction_type,
    idempotency_key=idempotency_key,
    reference_id=reference_id,
    description=description,
    created_by=created_by,
    status="DRAFT",
    request_id=current_request_id.get(),
    request_hash=request_hash,
)

        db.add(journal)
        db.flush()

        # ----------------------------------------------------
        # 9. Insert immutable ledger entries
        # ----------------------------------------------------

        snapshot_deltas = {}

        for index, entry in enumerate(entries, start=1):

            amount = Decimal(str(entry["amount"]))
            currency = entry["currency"].strip().upper()

            entry_key = f"{idempotency_key}:{index}"

            entry_data = {
                "journal_id": str(journal.journal_id),
                "account_id": int(entry["account_id"]),
                "entry_type": entry["entry_type"],
                "amount": amount,
                "currency": currency,
                "effective_date": journal_time,
                "created_by": created_by,
                "reference_type": entry.get("reference_type"),
                "reference_id": entry.get("reference_id"),
                "narrative": entry.get("narrative"),
                "metadata": entry.get("metadata", {}),
                "idempotency_key": entry_key,
            }

            # Generate SHA-256 hash.

            current_hash = calculate_hash(
                entry_data,
                previous_hash,
            )

            # Position comes from the chain row we hold FOR UPDATE, so a
            # rollback also rolls the allocation back (no gaps; migration 018).
            next_position = chain_state.last_position + 1

            ledger_entry = LedgerEntry(
                chain_position=next_position,
                journal_id=journal.journal_id,
                account_id=int(entry["account_id"]),
                entry_type=entry["entry_type"],
                amount=amount,
                currency=currency,
                effective_date=journal_time,
                created_by=created_by,
                reference_type=entry.get("reference_type"),
                reference_id=entry.get("reference_id"),
                narrative=entry.get("narrative"),
                entry_hash=current_hash,
                previous_hash=previous_hash,
                idempotency_key=entry_key,
                entry_metadata=entry.get("metadata", {}),
            )

            db.add(ledger_entry)

            # Flush writes the entry with its explicit chain position.

            db.flush()

            # Advance global hash chain.

            previous_hash = current_hash

            chain_state.last_hash = current_hash
            chain_state.last_position = ledger_entry.chain_position

            delta = snapshot_deltas.setdefault(
                int(entry["account_id"]),
                {"currency": currency, "debit": Decimal("0.0000"),
                 "credit": Decimal("0.0000"), "count": 0, "position": 0},
            )
            delta["debit" if entry["entry_type"] == "DEBIT" else "credit"] += amount
            delta["count"] += 1
            delta["position"] = ledger_entry.chain_position

        # Keep the materialised balance cache in the same transaction.
        apply_snapshot_deltas(db, snapshot_deltas)

        # ----------------------------------------------------
        # 10. Mark journal as POSTED
        # ----------------------------------------------------

        journal.status = "POSTED"
        journal.posted_at = datetime.now(timezone.utc)

        # ----------------------------------------------------
        # 11. Commit entire transaction atomically
        # ----------------------------------------------------

        journal_id = str(journal.journal_id)

        if before_commit is not None:
            before_commit(db, journal.journal_id)

        db.commit()

        return {
            "journal_id": journal_id,
            "status": "POSTED",
            "entries_count": len(entries),
            "last_hash": previous_hash,
        }

    except Exception:

        db.rollback()
        raise