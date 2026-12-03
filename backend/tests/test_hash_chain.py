from app.utils.hash_chain import calculate_hash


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