"""P1: idempotency duplicate-key and interrupted-request behaviour, against the CURRENT design (ADR-005).

Current design recap (transaction_executor.py):
  * a bookkeeping session INSERTs the (user, key) row as PROCESSING and keeps that transaction OPEN
    for the whole request; a SEPARATE session posts the journal (own commit);
  * success -> row COMPLETED + stored response; business failure -> row FAILED (retry allowed);
  * unexpected exception -> the bookkeeping transaction is rolled back, leaving no row behind;
  * the ledger-level key `<user>:<key>:g<generation>` is globally UNIQUE and is the backstop that
    prevents a second posting even if the bookkeeping row was lost.

"Interrupted request" is simulated here by making one internal step raise at a precise point. REAL operating-system
process termination (a worker killed at four lifecycle points) is covered separately in test_crash_recovery_p1.py
(P1 Step 2 Stage 7; evidence in docs/crash-recovery-evidence.md), which also shows the dropped-connection rollback.
"""

import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from src.database import SessionLocal
from src.services import transaction_executor as executor
from src.services.transaction_executor import process_transaction
from tests.conftest import new_key
from tests.integration.test_api_transactions import balance, deposit_body, post

_POS = iter(range(930_000_000, 930_100_000))        # never committed


def _count(sql, **params):
    db = SessionLocal()
    try:
        return db.execute(text(sql), params).scalar_one()
    finally:
        db.close()


def _idem_rows(user, key):
    db = SessionLocal()
    try:
        return db.execute(text("SELECT status, generation, journal_id FROM idempotency_keys "
                               "WHERE user_id = :u AND idempotency_key = :k"),
                          {"u": user, "k": key}).all()
    finally:
        db.close()


def _journals_for(user, key):
    return _count("SELECT count(*) FROM journal_transactions WHERE idempotency_key LIKE :p",
                  p=f"{user}:{key}:g%")


# ------------------------------------------------------ duplicate keys at the database layer

def _journal(db):
    return db.execute(text("""
        INSERT INTO journal_transactions (transaction_type, idempotency_key, created_by, status)
        VALUES ('TEST', :k, 'p1-test', 'DRAFT') RETURNING journal_id"""),
        {"k": f"p1-j-{uuid.uuid4().hex}"}).scalar_one()


def _entry_sql():
    return text("""
        INSERT INTO ledger_entries
          (journal_id, account_id, entry_type, amount, currency, created_by, effective_date, hash,
           idempotency_key, chain_position, metadata)
        OVERRIDING SYSTEM VALUE
        VALUES (:j, :a, 'DEBIT', 1, 'INR', 'p1-test', now(), repeat('a', 64), :k, :p, '{}')""")


def test_database_rejects_a_duplicate_ledger_entry_idempotency_key(funded_wallets):
    a, _ = funded_wallets
    key = f"p1-dup-{uuid.uuid4().hex}"
    db = SessionLocal()
    try:
        j = _journal(db)
        db.execute(_entry_sql(), {"j": j, "a": a, "k": key, "p": next(_POS)})
        with pytest.raises(IntegrityError) as exc:
            db.execute(_entry_sql(), {"j": j, "a": a, "k": key, "p": next(_POS)})
        assert exc.value.orig.sqlstate == "23505"
        assert exc.value.orig.diag.constraint_name == "ledger_entries_idempotency_key_key"
    finally:
        db.rollback()
        db.close()


def test_database_rejects_a_duplicate_chain_position(funded_wallets):
    a, _ = funded_wallets
    db = SessionLocal()
    try:
        j = _journal(db)
        pos = next(_POS)
        db.execute(_entry_sql(), {"j": j, "a": a, "k": f"p1-{uuid.uuid4().hex}", "p": pos})
        with pytest.raises(IntegrityError) as exc:
            db.execute(_entry_sql(), {"j": j, "a": a, "k": f"p1-{uuid.uuid4().hex}", "p": pos})
        assert exc.value.orig.diag.constraint_name == "ledger_entries_chain_position_unique"
    finally:
        db.rollback()
        db.close()


def test_database_rejects_a_duplicate_journal_idempotency_key():
    key = f"p1-dupj-{uuid.uuid4().hex}"
    db = SessionLocal()
    try:
        ins = text("INSERT INTO journal_transactions (transaction_type, idempotency_key, created_by, status) "
                   "VALUES ('TEST', :k, 'p1-test', 'DRAFT')")
        db.execute(ins, {"k": key})
        with pytest.raises(IntegrityError) as exc:
            db.execute(ins, {"k": key})
        assert exc.value.orig.diag.constraint_name == "journal_transactions_idempotency_key_key"
    finally:
        db.rollback()
        db.close()


def test_database_rejects_a_duplicate_user_key_pair_but_allows_same_key_for_another_user():
    key = f"p1-uk-{uuid.uuid4().hex}"
    db = SessionLocal()
    try:
        ins = text("""INSERT INTO idempotency_keys (user_id, idempotency_key, generation, endpoint,
                        request_hash, status, expires_at)
                      VALUES (:u, :k, 1, '/api/v1/transactions', repeat('b', 64), 'PROCESSING',
                              now() + interval '1 hour')""")
        db.execute(ins, {"u": "p1-user-a", "k": key})
        db.execute(ins, {"u": "p1-user-b", "k": key})                       # different user: fine
        with pytest.raises(IntegrityError) as exc:
            db.execute(ins, {"u": "p1-user-a", "k": key})
        assert exc.value.orig.diag.constraint_name == "uq_idempotency_user_key"
    finally:
        db.rollback()
        db.close()


def test_status_check_constraint_rejects_unknown_idempotency_status():
    db = SessionLocal()
    try:
        with pytest.raises(IntegrityError) as exc:
            db.execute(text("""INSERT INTO idempotency_keys (user_id, idempotency_key, generation,
                                 endpoint, request_hash, status, expires_at)
                               VALUES ('p1', :k, 1, '/x', repeat('b', 64), 'STUCK',
                                       now() + interval '1 hour')"""), {"k": uuid.uuid4().hex})
        assert exc.value.orig.sqlstate == "23514"                           # check_violation
    finally:
        db.rollback()
        db.close()


# ----------------------------------------------------------- replay semantics at the API layer

def test_replay_returns_identical_body_marks_header_and_posts_nothing_new(client, wallet_factory):
    w, owner = wallet_factory()
    key = new_key()
    first = post(client, owner, deposit_body(w, "100"), key)
    entries_before = _count("SELECT count(*) FROM ledger_entries")
    again = post(client, owner, deposit_body(w, "100"), key)
    assert (first.status_code, again.status_code) == (201, 200)
    assert again.json() == first.json()
    assert again.headers.get("Idempotent-Replayed") == "true"
    assert "Idempotent-Replayed" not in first.headers
    assert _count("SELECT count(*) FROM ledger_entries") == entries_before
    assert balance(client, w) == 100


def test_request_hash_is_canonical_so_key_order_does_not_matter(client, wallet_factory):
    w, owner = wallet_factory()
    key = new_key()
    body = deposit_body(w, "75")
    reordered = {"payload": dict(reversed(list(body["payload"].items()))),
                 "transaction_type": body["transaction_type"]}
    first = post(client, owner, body, key)
    again = post(client, owner, reordered, key)
    assert (first.status_code, again.status_code) == (201, 200)
    assert again.json() == first.json()


def test_same_key_with_a_different_body_is_a_conflict_and_posts_nothing(client, wallet_factory):
    w, owner = wallet_factory()
    key = new_key()
    assert post(client, owner, deposit_body(w, "100"), key).status_code == 201
    entries_before = _count("SELECT count(*) FROM ledger_entries")
    other = post(client, owner, deposit_body(w, "200"), key)
    assert other.status_code == 409 and other.json()["error"]["type"] == "IDEMPOTENCY_CONFLICT"
    assert _count("SELECT count(*) FROM ledger_entries") == entries_before
    assert balance(client, w) == 100


def test_failed_business_rejection_is_stored_as_FAILED_then_retry_with_same_key_is_allowed(
        client, wallet_factory):
    w, owner = wallet_factory(balance="50")
    key = new_key()
    body = {"transaction_type": "CUSTOMER_WITHDRAWAL",
            "payload": {"account_id": w, "amount": "80", "currency": "INR",
                        "beneficiary_verified": True, "beneficiary_reference": "ACC1"}}
    assert post(client, owner, body, key).status_code == 422
    assert [r[0] for r in _idem_rows(owner, key)] == ["FAILED"]
    post(client, "ADMIN:ops", deposit_body(w, "100"), new_key())          # now funds exist
    retry = post(client, owner, body, key)
    assert retry.status_code == 201
    assert [r[0] for r in _idem_rows(owner, key)] == ["COMPLETED"]
    assert balance(client, w) == 70


# ---------------------------------------------------------- interrupted requests (simulated)

def _body(w):
    return deposit_body(w, "100")


def test_crash_before_the_ledger_commit_leaves_no_row_and_the_retry_posts_exactly_once(
        wallet_factory, monkeypatch):
    w, owner = wallet_factory()
    key = new_key()

    real = executor.post_transaction
    monkeypatch.setattr(executor, "post_transaction",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("simulated crash")))
    with pytest.raises(RuntimeError, match="simulated crash"):
        process_transaction(owner, key, _body(w))
    monkeypatch.setattr(executor, "post_transaction", real)

    assert _idem_rows(owner, key) == []                    # bookkeeping rolled back: nothing stuck
    assert _journals_for(owner, key) == 0
    assert _count("SELECT count(*) FROM idempotency_keys WHERE status = 'PROCESSING' "
                  "AND user_id = :u", u=owner) == 0

    result = process_transaction(owner, key, _body(w))     # the client retries the same request
    assert result.status_code == 201
    assert [r[0] for r in _idem_rows(owner, key)] == ["COMPLETED"]
    assert _journals_for(owner, key) == 1


def test_crash_after_the_ledger_commit_cannot_double_post_on_retry(wallet_factory, monkeypatch):
    """The nastiest window: the journal COMMITTED, the bookkeeping row then rolled back."""
    w, owner = wallet_factory()
    key = new_key()

    real = executor.render_journal
    monkeypatch.setattr(executor, "render_journal",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("simulated crash")))
    with pytest.raises(RuntimeError, match="simulated crash"):
        process_transaction(owner, key, _body(w))
    monkeypatch.setattr(executor, "render_journal", real)

    assert _idem_rows(owner, key) == []                    # the key row is gone ...
    assert _journals_for(owner, key) == 1                  # ... but the journal is committed
    entries = _count("SELECT count(*) FROM ledger_entries WHERE idempotency_key LIKE :p",
                     p=f"{owner}:{key}:g%")
    assert entries == 2

    retry = process_transaction(owner, key, _body(w))      # same key, same body
    assert retry.status_code in (200, 201)
    assert _journals_for(owner, key) == 1                  # global ledger key blocked a 2nd posting
    assert _count("SELECT count(*) FROM ledger_entries WHERE idempotency_key LIKE :p",
                  p=f"{owner}:{key}:g%") == 2
    assert [r[0] for r in _idem_rows(owner, key)] == ["COMPLETED"]
    assert retry.body["journal_id"] == _journal_id(owner, key)


def _journal_id(owner, key):
    db = SessionLocal()
    try:
        return str(db.execute(text("SELECT journal_id FROM journal_transactions "
                                   "WHERE idempotency_key LIKE :p"), {"p": f"{owner}:{key}:g%"}).scalar_one())
    finally:
        db.close()


def test_a_duplicate_arriving_while_the_owner_is_mid_flight_waits_then_replays(
        wallet_factory, monkeypatch):
    """Deterministic version of the concurrent duplicate: the owner is held inside the posting step."""
    w, owner = wallet_factory()
    key = new_key()
    entered, release = threading.Event(), threading.Event()
    real = executor.post_transaction

    def held(*args, **kwargs):
        entered.set()
        assert release.wait(20), "test harness never released the owner"
        return real(*args, **kwargs)

    monkeypatch.setattr(executor, "post_transaction", held)
    with ThreadPoolExecutor(max_workers=2) as pool:
        owner_future = pool.submit(process_transaction, owner, key, _body(w))
        assert entered.wait(20), "owner never reached the posting step"
        # The owner's PROCESSING row is uncommitted, so no other session can see it ...
        assert _idem_rows(owner, key) == []
        dup_future = pool.submit(process_transaction, owner, key, _body(w))
        time.sleep(0.7)
        assert not dup_future.done(), "duplicate did not wait for the in-flight owner"
        release.set()
        first, dup = owner_future.result(30), dup_future.result(30)

    assert first.status_code == 201 and dup.status_code == 200 and dup.replayed is True
    assert dup.body == first.body
    assert _journals_for(owner, key) == 1
    assert [r[0] for r in _idem_rows(owner, key)] == ["COMPLETED"]


def test_an_abandoned_PROCESSING_row_is_treated_as_retryable(wallet_factory):
    """If a PROCESSING row ever does exist (e.g. written by older code), the next request takes it over."""
    w, owner = wallet_factory()
    key = new_key()
    db = SessionLocal()
    try:
        db.execute(text("""INSERT INTO idempotency_keys (user_id, idempotency_key, generation, endpoint,
                             request_hash, status, expires_at)
                           VALUES (:u, :k, 1, '/api/v1/transactions', :h, 'PROCESSING',
                                   now() + interval '1 hour')"""),
                   {"u": owner, "k": key, "h": executor.canonical_hash(_body(w))})
        db.commit()
    finally:
        db.close()
    result = process_transaction(owner, key, _body(w))
    assert result.status_code == 201
    assert [r[0] for r in _idem_rows(owner, key)] == ["COMPLETED"]
    assert _journals_for(owner, key) == 1


def test_many_concurrent_duplicates_post_exactly_once(wallet_factory):
    w, owner = wallet_factory()
    key = new_key()
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: process_transaction(owner, key, _body(w)), range(8)))
    assert sorted(r.status_code for r in results) == [200] * 7 + [201]
    assert len({r.body["journal_id"] for r in results}) == 1
    assert _journals_for(owner, key) == 1
