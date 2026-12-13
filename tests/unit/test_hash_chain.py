from src.utils.hash_chain import calculate_hash


def test_same_data_produces_same_hash():
    entry = {
        "account_id": 1,
        "entry_type": "DEBIT",
        "amount": "5000.0000",
        "currency": "INR"
    }

    hash1 = calculate_hash(entry)
    hash2 = calculate_hash(entry)

    assert hash1 == hash2


def test_different_data_produces_different_hash():
    entry1 = {
        "account_id": 1,
        "amount": "5000.0000"
    }

    entry2 = {
        "account_id": 1,
        "amount": "6000.0000"
    }

    assert calculate_hash(entry1) != calculate_hash(entry2)


def test_previous_hash_changes_result():
    entry = {
        "account_id": 1,
        "amount": "5000.0000"
    }

    hash1 = calculate_hash(entry, "previous_A")
    hash2 = calculate_hash(entry, "previous_B")

    assert hash1 != hash2

from decimal import Decimal

from src.utils.hash_chain import calculate_hash


def test_decimal_scale_does_not_change_hash():
    entry_a = {
        "amount": Decimal("50.00"),
        "currency": "INR",
    }

    entry_b = {
        "amount": Decimal("50.0000"),
        "currency": "INR",
    }

    assert calculate_hash(entry_a) == calculate_hash(entry_b)