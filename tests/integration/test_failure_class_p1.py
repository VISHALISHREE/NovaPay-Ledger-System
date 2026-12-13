"""P1 Step 2 Stage 3: migration 022 (idempotency_keys.failure_class) and the additive lifecycle_state field.

Rules under test are those written in ADR-008 BEFORE implementation:
  * 4xx -> REJECTED, everything else -> FAILED, NULL unless status = FAILED;
  * a retried or successful key has the class cleared;
  * lifecycle_state is POSTED, or REVERSED when a POSTED REVERSAL journal references the journal
    (derived, the original journal row is never updated);
  * a stored response is a snapshot, a live GET reflects later reversals.
Migration tests run inside one transaction in a throwaway schema and always ROLLBACK.
"""

import re
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from src.database import SessionLocal
from src.errors import ApiError
from src.services import transaction_executor as executor
from src.services.lifecycle import classify_failure, lifecycle_state
from src.services.transaction_executor import process_transaction
from tests.conftest import new_key
from tests.integration.test_api_transactions import deposit_body, p2p_body, post
from tests.integration.test_refunds import pay
from tests.integration.test_transaction_types import ADMIN, tx

_here = Path(__file__).resolve()
ROOT = next(p for p in _here.parents if (p / "migrations").is_dir())
MIGRATION = ROOT / "migrations" / "022_idempotency_failure_class.sql"


def _row(user, key):
    db = SessionLocal()
    try:
        return db.execute(text(
            "SELECT status, failure_class, failure_class_backfilled, response_status, generation "
            "FROM idempotency_keys WHERE user_id = :u AND idempotency_key = :k"),
            {"u": user, "k": key}).one()
    finally:
        db.close()


def _retryable(user, key):
    db = SessionLocal()
    try:
        return db.execute(text("SELECT failure_retryable FROM idempotency_keys "
                               "WHERE user_id = :u AND idempotency_key = :k"), {"u": user, "k": key}).scalar_one()
    finally:
        db.close()


# ------------------------------------------------------------------ classification rules (pure)
@pytest.mark.parametrize("status", [400, 401, 403, 404, 409, 422, 429, 499])
def test_4xx_is_rejected(status):
    assert classify_failure(status) == "REJECTED"


@pytest.mark.parametrize("status", [500, 502, 503, 504, 599])
def test_5xx_is_failed(status):
    assert classify_failure(status) == "FAILED"


@pytest.mark.parametrize("status", [0, 200, 201, 302, 399, 600])
def test_anything_not_4xx_is_failed(status):
    assert classify_failure(status) == "FAILED"


@pytest.mark.parametrize("status", [400, 404, 409, 422, 429])
def test_retryable_4xx_is_failed_not_rejected(status):
    assert classify_failure(status, retryable=True) == "FAILED"
    assert classify_failure(status, retryable=False) == "REJECTED"


@pytest.mark.parametrize("status", [500, 503])
def test_retryability_does_not_change_5xx(status):
    assert classify_failure(status, retryable=True) == classify_failure(status) == "FAILED"


def test_error_metadata_is_internal_and_defaults_to_not_retryable():
    from src.errors import ApiError as E, business_rule, error_body, retryable_conflict, service_unavailable
    assert E(409, "CONFLICT", "TXN_4091", "m").retryable is False          # default preserves old behaviour
    assert business_rule("X", "TXN_4002", "m").retryable is False
    c = retryable_conflict("Loan state changed during processing; retry.")
    assert (c.status, c.error_type, c.code, c.retryable) == (409, "CONFLICT", "TXN_4091", True)
    assert service_unavailable("down", 5).retryable is True
    body = error_body(c, "rid")["error"]
    assert "retryable" not in body and "retryable" not in body["details"]  # API body unchanged


def test_lifecycle_state_rules():
    assert lifecycle_state("POSTED", False) == "POSTED"
    assert lifecycle_state("POSTED", True) == "REVERSED"
    assert lifecycle_state("DRAFT", False) == "DRAFT"
    assert lifecycle_state("DRAFT", True) == "DRAFT"      # only POSTED journals can be reversed


# ------------------------------------------------------------------ recorded by the application
def _failing_transfer(client, wallet_factory):
    w, u = wallet_factory(balance="10")
    w2, _ = wallet_factory(owner=u)
    return w, w2, u, p2p_body(w, w2, "100.00")


def test_business_rule_failure_is_recorded_as_rejected(client, wallet_factory):
    w, w2, u, body = _failing_transfer(client, wallet_factory)
    key = new_key()
    r = post(client, u, body, key)
    assert r.status_code == 422
    status, cls, backfilled, resp, _ = _row(u, key)
    assert (status, cls, backfilled, resp) == ("FAILED", "REJECTED", False, 422)
    assert _retryable(u, key) is False


def test_not_found_failure_is_rejected(client, wallet_factory):
    w, u = wallet_factory(balance="10")
    body = p2p_body(w, 9_000_000_000_001, "1.00")
    key = new_key()
    r = post(client, u, body, key)
    assert 400 <= r.status_code < 500
    status, cls, _, resp = _row(u, key)[:4]
    assert (status, cls, resp) == ("FAILED", "REJECTED", r.status_code)


def test_5xx_api_error_is_recorded_as_failed(client, wallet_factory, monkeypatch):
    w, w2, u, body = _failing_transfer(client, wallet_factory)

    def boom(*a, **k):
        raise ApiError(503, "SERVICE_UNAVAILABLE", "TXN_5030", "dependency down")
    monkeypatch.setattr(executor, "_execute", boom)
    key = new_key()
    with pytest.raises(ApiError) as exc:
        process_transaction(u, key, body)
    assert exc.value.status == 503
    status, cls, backfilled, resp = _row(u, key)[:4]
    assert (status, cls, backfilled, resp) == ("FAILED", "FAILED", False, 503)
    assert _retryable(u, key) is False           # this ApiError was not marked retryable


def test_transient_conflict_is_failed_and_retryable_but_http_response_is_unchanged(client, wallet_factory,
                                                                                     monkeypatch):
    from src.errors import retryable_conflict
    w, w2, u, body = _failing_transfer(client, wallet_factory)

    def boom(*a, **k):
        raise retryable_conflict("Balance changed during processing; retry.")
    monkeypatch.setattr(executor, "_execute", boom)
    key = new_key()
    r = post(client, u, body, key)
    assert r.status_code == 409
    err = r.json()["error"]
    assert (err["type"], err["code"]) == ("CONFLICT", "TXN_4091") and "retryable" not in err
    status, cls, backfilled, resp = _row(u, key)[:4]
    assert (status, cls, backfilled, resp) == ("FAILED", "FAILED", False, 409)
    assert _retryable(u, key) is True


def test_business_rule_conflict_is_rejected_and_not_retryable(client, wallet_factory):
    """ALREADY_REVERSED-style refusals are 422 business rules; a 409 IDEMPOTENCY_CONFLICT is also a refusal."""
    w, w2, u, body = _failing_transfer(client, wallet_factory)
    key = new_key()
    assert post(client, u, body, key).status_code == 422
    assert _row(u, key)[1] == "REJECTED" and _retryable(u, key) is False
    other = {**body, "payload": {**body["payload"], "amount": "5.00"}}
    r = post(client, u, other, key)                      # same key, different body
    assert r.status_code == 409 and r.json()["error"]["type"] == "IDEMPOTENCY_CONFLICT"
    assert _row(u, key)[:2] == ("FAILED", "REJECTED")    # raised before the row is touched: unchanged


def test_unexpected_exception_leaves_no_row_and_so_no_class(client, wallet_factory, monkeypatch):
    w, w2, u, body = _failing_transfer(client, wallet_factory)
    monkeypatch.setattr(executor, "_execute", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
    key = new_key()
    with pytest.raises(RuntimeError):
        process_transaction(u, key, body)
    db = SessionLocal()
    try:
        assert db.execute(text("SELECT count(*) FROM idempotency_keys WHERE user_id=:u AND idempotency_key=:k"),
                          {"u": u, "k": key}).scalar_one() == 0
    finally:
        db.close()


def test_retry_after_rejection_clears_class_when_it_succeeds(client, wallet_factory):
    w, w2, u, body = _failing_transfer(client, wallet_factory)
    key = new_key()
    assert post(client, u, body, key).status_code == 422
    assert _row(u, key)[1] == "REJECTED"
    assert post(client, u, deposit_body(w, "1000.00")).status_code == 201     # fund the sender
    r = post(client, u, body, key)                                             # same key, same body
    assert r.status_code == 201
    status, cls, backfilled, resp, _ = _row(u, key)
    assert (status, cls, backfilled, resp) == ("COMPLETED", None, False, 201)
    assert _retryable(u, key) is None


def test_retry_after_rejection_that_fails_again_is_rejected_again(client, wallet_factory):
    w, w2, u, body = _failing_transfer(client, wallet_factory)
    key = new_key()
    assert post(client, u, body, key).status_code == 422
    assert post(client, u, body, key).status_code == 422
    status, cls, _, resp, _ = _row(u, key)
    assert (status, cls, resp) == ("FAILED", "REJECTED", 422)


def test_expired_key_rotation_clears_class(client, wallet_factory):
    w, w2, u, body = _failing_transfer(client, wallet_factory)
    key = new_key()
    assert post(client, u, body, key).status_code == 422
    db = SessionLocal()
    try:   # age the bookkeeping row only (idempotency_keys is not the ledger)
        db.execute(text("UPDATE idempotency_keys SET expires_at = now() - interval '1 minute' "
                        "WHERE user_id = :u AND idempotency_key = :k"), {"u": u, "k": key})
        db.commit()
    finally:
        db.close()
    assert post(client, u, deposit_body(w, "1000.00")).status_code == 201
    assert post(client, u, body, key).status_code == 201                       # new generation, succeeds
    status, cls, _, _, gen = _row(u, key)
    assert (status, cls, gen) == ("COMPLETED", None, 2)


# ------------------------------------------------------------------ constraints on the live table
@pytest.mark.parametrize("sql", [
    # a class on a COMPLETED row
    "UPDATE idempotency_keys SET failure_class = 'REJECTED' WHERE id = :id AND status = 'COMPLETED'",
    # an unknown class value on a FAILED row
    "UPDATE idempotency_keys SET failure_class = 'BOGUS' WHERE id = :id AND status = 'FAILED'",
    # backfilled flag without a class
    "UPDATE idempotency_keys SET failure_class_backfilled = TRUE, failure_class = NULL WHERE id = :id",
])
def test_check_constraints_reject_invalid_combinations(client, wallet_factory, sql):
    w, w2, u, body = _failing_transfer(client, wallet_factory)
    ok_key, bad_key = new_key(), new_key()
    assert post(client, u, deposit_body(w, "1000.00"), ok_key).status_code == 201     # COMPLETED row
    assert post(client, u, p2p_body(w, w2, "100000.00"), bad_key).status_code == 422  # FAILED row
    db = SessionLocal()
    try:
        row_id = db.execute(text("SELECT id FROM idempotency_keys WHERE user_id=:u AND idempotency_key=:k"),
                            {"u": u, "k": ok_key if "COMPLETED" in sql else bad_key}).scalar_one()
        with pytest.raises(IntegrityError):
            db.execute(text(sql), {"id": row_id})
    finally:
        db.rollback()
        db.close()


# ------------------------------------------------------------------ backfill evidence on the live test DB
def test_every_failed_row_with_a_response_status_is_classified_consistently():
    db = SessionLocal()
    try:
        unclassified = db.execute(text(
            "SELECT count(*) FROM idempotency_keys WHERE status = 'FAILED' AND response_status IS NOT NULL "
            "AND failure_class IS NULL")).scalar_one()
        assert unclassified == 0
        wrong = db.execute(text("""
            SELECT count(*) FROM idempotency_keys
            WHERE failure_class IS NOT NULL
              AND failure_class <> CASE WHEN failure_retryable IS TRUE THEN 'FAILED'
                                        WHEN response_status BETWEEN 400 AND 499 THEN 'REJECTED' ELSE 'FAILED' END
        """)).scalar_one()
        assert wrong == 0
        stray = db.execute(text(
            "SELECT count(*) FROM idempotency_keys WHERE status <> 'FAILED' AND failure_class IS NOT NULL")
        ).scalar_one()
        assert stray == 0
    finally:
        db.close()


# ------------------------------------------------------------------ migration: backfill, idempotency, rollback
def _rollback_sql():
    text_ = MIGRATION.read_text(encoding="utf-8")
    lines = []
    capture = False
    for line in text_.splitlines():
        if line.startswith("-- Rollback"):
            capture = True
            continue
        if capture:
            if not line.startswith("--"):
                break
            lines.append(line[2:].strip())
    sql = " ".join(lines)
    assert "DROP COLUMN" in sql
    return sql


def test_migration_backfill_idempotency_and_rollback_on_scratch_schema():
    sql = MIGRATION.read_text(encoding="utf-8")
    db = SessionLocal()
    conn = db.connection()
    try:
        conn.exec_driver_sql("CREATE SCHEMA scratch_p1_s3")
        conn.exec_driver_sql("SET LOCAL search_path TO scratch_p1_s3")
        conn.exec_driver_sql("CREATE TABLE idempotency_keys (LIKE public.idempotency_keys INCLUDING DEFAULTS INCLUDING IDENTITY)")
        conn.exec_driver_sql("ALTER TABLE idempotency_keys DROP COLUMN failure_class, "
                             "DROP COLUMN failure_class_backfilled")      # reproduce the pre-022 shape
        rows = [("FAILED", 404), ("FAILED", 422), ("FAILED", 409), ("FAILED", 503), ("FAILED", 500),
                ("FAILED", None), ("COMPLETED", 201), ("PROCESSING", None)]
        for i, (st, code) in enumerate(rows):
            conn.exec_driver_sql(
                "INSERT INTO idempotency_keys (user_id, idempotency_key, endpoint, request_hash, status, "
                "response_status, expires_at) VALUES (%s, %s, 'e', %s, %s, %s, now() + interval '1 day')",
                (f"u{i}", f"k{i}", "0" * 64, st, code))

        conn.exec_driver_sql(sql)
        conn.exec_driver_sql(sql)                         # idempotent: second run is a no-op
        got = {(r[0], r[1]): (r[2], r[3]) for r in conn.exec_driver_sql(
            "SELECT status, response_status, failure_class, failure_class_backfilled FROM idempotency_keys")}
        assert got[("FAILED", 404)] == ("REJECTED", True)
        assert got[("FAILED", 422)] == ("REJECTED", True)
        assert got[("FAILED", 409)] == ("REJECTED", True)
        assert got[("FAILED", 503)] == ("FAILED", True)
        assert got[("FAILED", 500)] == ("FAILED", True)
        assert got[("FAILED", None)] == (None, False)     # no evidence: left unclassified, not guessed
        assert got[("COMPLETED", 201)] == (None, False)
        assert got[("PROCESSING", None)] == (None, False)
        # existing evidence columns are untouched
        assert conn.exec_driver_sql("SELECT count(*) FROM idempotency_keys WHERE status='FAILED' "
                                    "AND response_status = 404").scalar() == 1
        # constraints exist after the double apply (exactly once)
        assert conn.exec_driver_sql(
            "SELECT count(*) FROM pg_constraint WHERE conrelid = 'idempotency_keys'::regclass "
            "AND conname IN ('idempotency_keys_failure_class_check','idempotency_keys_backfill_flag_check')"
        ).scalar() == 2

        conn.exec_driver_sql(_rollback_sql())            # the documented rollback
        cols = {r[0] for r in conn.exec_driver_sql(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema='scratch_p1_s3' AND table_name='idempotency_keys'")}
        assert "failure_class" not in cols and "failure_class_backfilled" not in cols
        assert conn.exec_driver_sql("SELECT count(*) FROM idempotency_keys").scalar() == len(rows)
        conn.exec_driver_sql(sql)                        # and it re-applies
    finally:
        db.rollback()
        db.close()
    check = SessionLocal()
    try:
        assert check.execute(text("SELECT count(*) FROM pg_namespace WHERE nspname='scratch_p1_s3'")).scalar_one() == 0
    finally:
        check.close()


def test_migration_touches_only_the_idempotency_table():
    body = "\n".join(l for l in MIGRATION.read_text(encoding="utf-8").splitlines()
                     if not l.lstrip().startswith("--"))
    assert not re.search(r"\b(ledger_entries|journal_transactions|ledger_chain_state)\b", body, re.I)
    assert not re.search(r"\b(truncate|delete\s+from|drop\s+table|disable\s+trigger)\b", body, re.I)


# ------------------------------------------------------------------ additive API field
def test_post_response_has_lifecycle_state_and_keeps_existing_fields(client, wallet_factory):
    w, u = wallet_factory(balance="0")
    r = post(client, u, deposit_body(w, "100.00"))
    assert r.status_code == 201
    body = r.json()
    assert body["lifecycle_state"] == "POSTED"
    for k in ("journal_id", "transaction_type", "status", "description", "created_by", "posted_at", "entries"):
        assert k in body                                  # nothing removed or renamed
    assert body["status"] == "POSTED"


def test_get_reflects_reversal_but_original_status_and_replay_snapshot_do_not_change(client, wallet_factory):
    w, u, original = pay(client, wallet_factory)
    key = new_key()
    first = post(client, u, {"transaction_type": "CUSTOMER_DEPOSIT",
                             "payload": deposit_body(w, "10.00")["payload"]}, key)
    assert first.status_code == 201
    jid = first.json()["journal_id"]

    def get(j):
        return client.get(f"/api/v1/transactions/{j}", headers={"X-User-Id": ADMIN}).json()

    assert get(original)["lifecycle_state"] == "POSTED"
    rev = tx(client, ADMIN, "REVERSAL", {"original_journal_id": original, "reason": "p1 stage3"})
    assert rev.status_code == 201
    assert rev.json()["lifecycle_state"] == "POSTED"            # the reversal itself is not reversed
    after = get(original)
    assert after["lifecycle_state"] == "REVERSED"
    assert after["status"] == "POSTED"                           # original journal row is never updated
    assert get(jid)["lifecycle_state"] == "POSTED"               # unrelated journal unchanged

    # replay of an old stored response is a snapshot of what was returned at the time
    replay = post(client, u, {"transaction_type": "CUSTOMER_DEPOSIT",
                              "payload": deposit_body(w, "10.00")["payload"]}, key)
    assert replay.status_code == 200 and replay.headers.get("Idempotent-Replayed") == "true"
    assert replay.json()["journal_id"] == jid


# ------------------------------------------------------------------ migration 023 (retryable) on a scratch schema
MIGRATION_023 = ROOT / "migrations" / "023_idempotency_failure_retryable.sql"


def test_migration_023_backfill_idempotency_and_rollback_on_scratch_schema():
    sql = MIGRATION_023.read_text(encoding="utf-8")
    db = SessionLocal()
    conn = db.connection()
    try:
        conn.exec_driver_sql("CREATE SCHEMA scratch_p1_s4")
        conn.exec_driver_sql("SET LOCAL search_path TO scratch_p1_s4")
        conn.exec_driver_sql("CREATE TABLE idempotency_keys "
                             "(LIKE public.idempotency_keys INCLUDING DEFAULTS INCLUDING IDENTITY)")
        conn.exec_driver_sql("ALTER TABLE idempotency_keys DROP COLUMN failure_retryable")   # 022-shaped
        rows = [  # (status, code-in-body, class, backfilled)
            ("FAILED", "TXN_4091", "REJECTED", True),     # 022 labelled the transient conflict REJECTED
            ("FAILED", "TXN_5030", "FAILED", True),
            ("FAILED", "TXN_4001", "REJECTED", True),     # business rule: must stay REJECTED
            ("FAILED", "TXN_4091", "REJECTED", False),    # app-written row: never rewritten by the backfill
            ("COMPLETED", None, None, False),
        ]
        for i, (st, code, cls, bf) in enumerate(rows):
            body = None if code is None else '{"error": {"code": "%s"}}' % code
            conn.exec_driver_sql(
                "INSERT INTO idempotency_keys (user_id, idempotency_key, endpoint, request_hash, status, "
                "response_status, response_body, failure_class, failure_class_backfilled, expires_at) "
                "VALUES (%s, %s, 'e', %s, %s, 409, %s::jsonb, %s, %s, now() + interval '1 day')",
                (f"u{i}", f"k{i}", "0" * 64, st, body, cls, bf))
        conn.exec_driver_sql(sql)
        conn.exec_driver_sql(sql)                          # idempotent
        got = [tuple(r) for r in conn.exec_driver_sql(
            "SELECT user_id, failure_class, failure_retryable FROM idempotency_keys ORDER BY user_id")]
        assert got == [("u0", "FAILED", True), ("u1", "FAILED", True), ("u2", "REJECTED", None),
                       ("u3", "REJECTED", None), ("u4", None, None)]
        conn.exec_driver_sql("SAVEPOINT s")
        with pytest.raises(Exception):                     # a retryable flag needs a class
            conn.exec_driver_sql("UPDATE idempotency_keys SET failure_class = NULL, failure_retryable = TRUE "
                                 "WHERE user_id = 'u0'")
        conn.exec_driver_sql("ROLLBACK TO SAVEPOINT s")
        rb = [l[2:].strip() for l in sql.splitlines() if l.startswith("--   ALTER")]
        assert len(rb) == 2
        for stmt in rb:
            conn.exec_driver_sql(stmt)
        cols = {r[0] for r in conn.exec_driver_sql(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema='scratch_p1_s4' AND table_name='idempotency_keys'")}
        assert "failure_retryable" not in cols and "failure_class" in cols
        conn.exec_driver_sql(sql)
    finally:
        db.rollback()
        db.close()
