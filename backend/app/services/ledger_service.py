from decimal import Decimal, InvalidOperation
from collections import defaultdict


class LedgerValidationError(Exception):
    """Raised when a ledger transaction is invalid."""
    pass


def validate_entries(entries):
    """
    Validate that:
    1. A journal contains at least two entries.
    2. Every amount is positive.
    3. Every entry has a valid DEBIT or CREDIT type.
    4. Debits equal credits separately for each currency.
    """

    if len(entries) < 2:
        raise LedgerValidationError(
            "A journal must contain at least two entries."
        )

    totals = defaultdict(
        lambda: {
            "DEBIT": Decimal("0.0000"),
            "CREDIT": Decimal("0.0000")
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
                "Entry amount must be a positive finite number."
            )

        entry_type = entry.get("entry_type")
        currency = entry.get("currency")

        if entry_type not in ("DEBIT", "CREDIT"):
            raise LedgerValidationError(
                "Entry type must be DEBIT or CREDIT."
            )

        if not currency or len(currency) != 3:
            raise LedgerValidationError(
                "Every entry must have a valid three-character currency."
            )

        currency = currency.upper()

        totals[currency][entry_type] += amount

    for currency, amounts in totals.items():
        if amounts["DEBIT"] != amounts["CREDIT"]:
            raise LedgerValidationError(
                f"Unbalanced {currency} journal: "
                f"Debits={amounts['DEBIT']}, "
                f"Credits={amounts['CREDIT']}"
            )

    return True
