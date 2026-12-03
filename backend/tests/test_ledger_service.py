import pytest
from decimal import Decimal

from app.services.ledger_service import (
    validate_entries,
    LedgerValidationError,
)


def test_balanced_transaction():

    entries = [
        {
            "entry_type": "DEBIT",
            "amount": Decimal("1000"),
            "currency": "INR"
        },
        {
            "entry_type": "CREDIT",
            "amount": Decimal("1000"),
            "currency": "INR"
        },
    ]

    assert validate_entries(entries) is True

def test_unbalanced_transaction():

    entries = [
        {"entry_type": "DEBIT", "amount": Decimal("1000")},
        {"entry_type": "CREDIT", "amount": Decimal("900")},
    ]

    with pytest.raises(LedgerValidationError):
        validate_entries(entries)


def test_negative_amount():

    entries = [
        {"entry_type": "DEBIT", "amount": Decimal("-100")},
        {"entry_type": "CREDIT", "amount": Decimal("-100")},
    ]

    with pytest.raises(LedgerValidationError):
        validate_entries(entries)


def test_single_entry_rejected():

    entries = [
        {"entry_type": "DEBIT", "amount": Decimal("1000")},
    ]

    with pytest.raises(LedgerValidationError):
        validate_entries(entries)

def test_different_currencies_cannot_balance():

    entries = [
        {
            "entry_type": "DEBIT",
            "amount": Decimal("1000"),
            "currency": "INR"
        },
        {
            "entry_type": "CREDIT",
            "amount": Decimal("1000"),
            "currency": "USD"
        },
    ]

    with pytest.raises(LedgerValidationError):
        validate_entries(entries)