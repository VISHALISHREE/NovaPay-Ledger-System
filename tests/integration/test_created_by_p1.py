"""P1: creator metadata (Incident Card 12: 340 entries without a creator).

Layers tested, each against the CURRENT implementation:
  1. application check in `ledger_service.post_transaction` (empty / None / > 100 chars rejected)
  2. database NOT NULL on ledger_entries.created_by and journal_transactions.created_by
  3. the API takes the creator from the authenticated identity, never from the payload
  4. no existing ledger row has an empty or blank creator

A real gap was found while writing these tests: a whitespace-only creator ("   ") passed the
application check. It was first recorded here as `xfail(strict=True)`, then fixed in
`ledger_service.post_transaction` (surrounding whitespace is stripped before the check) and the marker
removed. The whitespace test performs no write: its entries are deliberately unbalanced, so the call
cannot post even if the creator check were to pass.
"""

import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from src.database import SessionLocal
from src.services.ledger_service import LedgerValidationError, post_transaction
from tests.conftest import new_key
from tests.integration.test_api_transactions import deposit_body, post

_POS = iter(range(920_000_000, 920_100_000))        # never committed: every use is rolled back


def _entries(a, b, amount="10.0000", credit_amount=None):
    return [
        {"account_id": a, "entry_type": "DEBIT", "amount": amount, "currency": "INR", "metadata": {}},
        {"account_id": b, "entry_type": "CREDIT", "amount": credit_amount or amount,
         "currency": "INR", "metadata": {}},
    ]


def _journals_with_key(key):
    db = SessionLocal()
    try:
        return db.execute(text("SELECT count(*) FROM journal_transactions WHERE idempotency_key = :k"),
                          {"k": key}).scalar_one()
    finally:
        db.close()


@pytest.mark.parametrize("creator", ["", None, "x" * 101], ids=["empty", "none", "101-chars"])
def test_application_rejects_missing_or_oversized_creator_and_writes_nothing(funded_wallets, creator):
    a, b = funded_wallets
    key = f"p1-creator-{uuid.uuid4().hex}"
    db = SessionLocal()
    try:
        with pytest.raises(LedgerValidationError, match="created_by"):
            post_transaction(db=db, transaction_type="CUSTOMER_DEPOSIT", idempotency_key=key,
                             entries=_entries(a, b), created_by=creator, description="p1")
    finally:
        db.close()
    assert _journals_with_key(key) == 0


def test_creator_of_exactly_100_chars_is_accepted_boundary(funded_wallets):
    a, b = funded_wallets
    key = f"p1-creator-{uuid.uuid4().hex}"
    db = SessionLocal()
    try:
        out = post_transaction(db=db, transaction_type="CUSTOMER_DEPOSIT", idempotency_key=key,
                               entries=_entries(b, a, "1.0000"), created_by="c" * 100, description="p1")
    finally:
        db.close()
    assert out["status"] == "POSTED"
    db = SessionLocal()
    try:
        stored = db.execute(text("SELECT DISTINCT created_by FROM ledger_entries WHERE journal_id = :j"),
                            {"j": out["journal_id"]}).scalars().all()
    finally:
        db.close()
    assert stored == ["c" * 100]


@pytest.mark.parametrize("creator", ["   ", "\t", "\n ", "\u00a0"],
                         ids=["spaces", "tab", "newline", "nbsp"])
def test_whitespace_only_creator_is_rejected(funded_wallets, creator):
    a, b = funded_wallets
    db = SessionLocal()
    try:
        # Unbalanced on purpose: if the creator check passes, validate_entries raises a *different*
        # message and nothing is written. If the creator is rejected, the message names created_by.
        with pytest.raises(LedgerValidationError, match="created_by"):
            post_transaction(db=db, transaction_type="CUSTOMER_DEPOSIT",
                             idempotency_key=f"p1-creator-{uuid.uuid4().hex}",
                             entries=_entries(a, b, "10.0000", "9.0000"),
                             created_by=creator, description="p1")
    finally:
        db.close()


def _journal_id(db, created_by="p1-test"):
    return db.execute(text("""
        INSERT INTO journal_transactions (transaction_type, idempotency_key, created_by, status)
        VALUES ('TEST', :k, :c, 'DRAFT') RETURNING journal_id"""),
        {"k": f"p1-j-{uuid.uuid4().hex}", "c": created_by}).scalar_one()


def test_database_rejects_null_creator_on_ledger_entries(funded_wallets):
    a, _ = funded_wallets
    db = SessionLocal()
    try:
        j = _journal_id(db)
        with pytest.raises(IntegrityError) as exc:
            db.execute(text("""
                INSERT INTO ledger_entries
                  (journal_id, account_id, entry_type, amount, currency, effective_date, hash,
                   idempotency_key, chain_position, metadata)
                OVERRIDING SYSTEM VALUE
                VALUES (:j, :a, 'DEBIT', 1, 'INR', now(), repeat('a', 64), :k, :p, '{}')"""),
                {"j": j, "a": a, "k": f"p1-e-{uuid.uuid4().hex}", "p": next(_POS)})
        assert exc.value.orig.sqlstate == "23502"                       # not_null_violation
        assert exc.value.orig.diag.column_name == "created_by"
    finally:
        db.rollback()
        db.close()


def test_database_rejects_null_creator_on_journal_transactions():
    db = SessionLocal()
    try:
        with pytest.raises(IntegrityError) as exc:
            db.execute(text("""
                INSERT INTO journal_transactions (transaction_type, idempotency_key, status)
                VALUES ('TEST', :k, 'DRAFT')"""), {"k": f"p1-j-{uuid.uuid4().hex}"})
        assert exc.value.orig.sqlstate == "23502"
        assert exc.value.orig.diag.column_name == "created_by"
    finally:
        db.rollback()
        db.close()


def test_creator_is_the_authenticated_actor_and_cannot_be_supplied_in_the_payload(client, wallet_factory):
    w, owner = wallet_factory()
    r = post(client, owner, deposit_body(w, "10"))
    assert r.status_code == 201
    assert r.json()["created_by"] == owner
    db = SessionLocal()
    try:
        stored = db.execute(text("SELECT DISTINCT created_by FROM ledger_entries "
                                 "WHERE journal_id = CAST(:j AS uuid)"),
                            {"j": r.json()["journal_id"]}).scalars().all()
    finally:
        db.close()
    assert stored == [owner]

    forged = deposit_body(w, "10", created_by="someone-else")
    bad = post(client, owner, forged, new_key())
    assert bad.status_code == 422                                       # unknown field refused


def test_no_ledger_or_journal_row_has_an_empty_creator():
    db = SessionLocal()
    try:
        entries = db.execute(text(
            "SELECT count(*) FROM ledger_entries WHERE btrim(created_by) = ''")).scalar_one()
        journals = db.execute(text(
            "SELECT count(*) FROM journal_transactions WHERE btrim(created_by) = ''")).scalar_one()
    finally:
        db.close()
    assert (entries, journals) == (0, 0)


def test_surrounding_whitespace_is_stripped_before_storing(funded_wallets):
    a, b = funded_wallets
    key = f"p1-creator-{uuid.uuid4().hex}"
    db = SessionLocal()
    try:
        out = post_transaction(db=db, transaction_type="CUSTOMER_DEPOSIT", idempotency_key=key,
                               entries=_entries(b, a, "1.0000"), created_by="  p1-padded-user \n",
                               description="p1")
    finally:
        db.close()
    db = SessionLocal()
    try:
        stored = db.execute(text("SELECT DISTINCT created_by FROM ledger_entries WHERE journal_id = :j"),
                            {"j": out["journal_id"]}).scalars().all()
        journal = db.execute(text("SELECT created_by FROM journal_transactions WHERE journal_id = :j"),
                             {"j": out["journal_id"]}).scalar_one()
    finally:
        db.close()
    assert stored == ["p1-padded-user"] and journal == "p1-padded-user"


def test_creator_over_100_chars_only_because_of_padding_is_accepted_after_strip(funded_wallets):
    a, b = funded_wallets
    db = SessionLocal()
    try:
        out = post_transaction(db=db, transaction_type="CUSTOMER_DEPOSIT",
                               idempotency_key=f"p1-creator-{uuid.uuid4().hex}",
                               entries=_entries(b, a, "1.0000"), created_by=" " + "d" * 100 + " ",
                               description="p1")
    finally:
        db.close()
    assert out["status"] == "POSTED"


def test_api_actor_that_is_only_whitespace_is_refused_and_writes_nothing(client, wallet_factory):
    w, _owner = wallet_factory()
    before = _entry_count()
    r = post(client, "   ", deposit_body(w, "10"), new_key())
    assert 400 <= r.status_code < 500, (r.status_code, r.text)
    assert _entry_count() == before


def _entry_count():
    db = SessionLocal()
    try:
        return db.execute(text("SELECT count(*) FROM ledger_entries")).scalar_one()
    finally:
        db.close()
