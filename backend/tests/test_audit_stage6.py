"""Stage 6: audit verification, anomaly detection, middleware, CLI, security.

Tamper tests NEVER modify committed ledger rows (the immutability triggers
forbid it). They copy real, committed entries into detached in-memory objects
and tamper with the copies, or they insert bad rows inside a transaction that
is always rolled back. Raw inserts use OVERRIDING SYSTEM VALUE with explicit
positions so the chain_position identity sequence is never consumed.
"""

import copy
import json
import logging
import os
import subprocess
import sys
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import select, text
from sqlalchemy.engine import make_url

from app.audit_log import sanitise_actor
from app.database import SessionLocal
from app.models.ledger import LedgerEntry
from app.services.anomaly_service import detect_anomalies
from app.services.audit_service import (
    check_chain_entries, verify_chain, verify_ledger_integrity,
)

ADMIN = "ADMIN:auditor"
_here = Path(__file__).resolve()
# repo checkout: <repo>/backend/tests ; container image: /app/tests
REPO = next(p for p in (_here.parents[1], _here.parents[2])
            if (p / "scripts" / "verify_hashes.py").exists())
ENTRY_FIELDS = ["chain_position", "journal_id", "account_id", "entry_type",
                "amount", "currency", "effective_date", "created_by",
                "reference_type", "reference_id", "narrative",
                "entry_metadata", "idempotency_key", "previous_hash",
                "entry_hash"]


def audit_get(client, path, user=ADMIN, **params):
    headers = {"X-User-Id": user} if user else {}
    return client.get(f"/api/v1/audit/{path}", params=params, headers=headers)


@pytest.fixture
def real_entries(funded_wallets):
    """A real, hash-valid run of committed entries as detached copies, plus
    the anchor (hash/position) preceding the run. Guarantees >= 2 entries."""

    db = SessionLocal()
    try:
        rows = db.execute(
            select(LedgerEntry).order_by(LedgerEntry.chain_position.desc())
            .limit(6)).scalars().all()
        rows = list(reversed(rows))
        copies = [SimpleNamespace(**{f: copy.deepcopy(getattr(r, f))
                                     for f in ENTRY_FIELDS}) for r in rows]
        anchor_pos = rows[0].chain_position - 1
        anchor_hash = db.execute(text(
            "SELECT hash FROM ledger_entries WHERE chain_position=:p"),
            {"p": anchor_pos}).scalar_one().strip()
    finally:
        db.close()
    return copies, anchor_hash, anchor_pos


def run(copies, anchor_hash, anchor_pos):
    return check_chain_entries(copies, anchor_hash, anchor_pos)


def types(errors):
    return {e["type"] for e in errors}


# ===================================================== tamper detection

def test_untampered_run_is_clean(real_entries):
    copies, h, p = real_entries
    errors, verified, *_ = run(copies, h, p)
    assert errors == [] and verified == len(copies)


def test_modified_amount_detected(real_entries):
    copies, h, p = real_entries
    target = copies[2]
    target.amount = target.amount + Decimal("0.0001")
    errors, *_ = run(copies, h, p)
    hit = [e for e in errors if e["type"] == "HASH_MISMATCH"]
    assert [e["chain_position"] for e in hit] == [target.chain_position]


def test_modified_stored_hash_detected(real_entries):
    copies, h, p = real_entries
    target = copies[1]
    target.entry_hash = "0" * 64
    errors, *_ = run(copies, h, p)
    # the entry itself no longer matches AND the next entry's link breaks
    assert "HASH_MISMATCH" in types(errors)
    broken = [e for e in errors if e["type"] == "BROKEN_HASH_LINK"]
    assert [e["chain_position"] for e in broken] == [copies[2].chain_position]


def test_broken_previous_hash_detected(real_entries):
    copies, h, p = real_entries
    copies[3].previous_hash = "f" * 64
    errors, *_ = run(copies, h, p)
    assert copies[3].chain_position in {
        e["chain_position"] for e in errors if e["type"] == "BROKEN_HASH_LINK"}


def test_incorrect_chain_position_detected(real_entries):
    copies, h, p = real_entries
    copies[2].chain_position += 7
    errors, *_ = run(copies, h, p)
    assert "INVALID_CHAIN_POSITION" in types(errors)


def test_missing_entry_detected(real_entries):
    copies, h, p = real_entries
    removed = copies.pop(2)
    errors, *_ = run(copies, h, p)
    kinds = types(errors)
    assert {"INVALID_CHAIN_POSITION", "BROKEN_HASH_LINK"} <= kinds
    assert errors[0]["chain_position"] == removed.chain_position + 1


def test_wrong_anchor_detected(real_entries):
    """A date-slice whose preceding entry differs is rejected at the boundary."""
    copies, h, p = real_entries
    errors, *_ = run(copies, "e" * 64, p)
    assert errors[0]["type"] == "BROKEN_HASH_LINK"
    assert errors[0]["chain_position"] == copies[0].chain_position


def test_incorrect_final_chain_state_detected():
    db = SessionLocal()
    try:
        real = db.execute(text(
            "SELECT last_position, last_hash FROM ledger_chain_state "
            "WHERE id=1")).first()
        # tamper inside a transaction that is rolled back
        db.execute(text("UPDATE ledger_chain_state SET last_position = "
                        "last_position + 3 WHERE id=1"))
        res = verify_chain(db)
        assert res["status"] == "FAILED"
        assert "CHAIN_POSITION_MISMATCH" in types(res["errors"])
        db.rollback()

        db.execute(text("UPDATE ledger_chain_state SET last_hash = :h "
                        "WHERE id=1"), {"h": "d" * 64})
        res = verify_chain(db)
        assert "CHAIN_HEAD_MISMATCH" in types(res["errors"])
        db.rollback()

        after = db.execute(text(
            "SELECT last_position, last_hash FROM ledger_chain_state "
            "WHERE id=1")).first()
        assert tuple(after) == tuple(real)
    finally:
        db.rollback()
        db.close()


def test_failed_positions_are_exact(real_entries):
    copies, h, p = real_entries
    copies[1].amount += Decimal("1")
    copies[4].amount += Decimal("1")
    errors, *_ = run(copies, h, p)
    mism = sorted(e["chain_position"] for e in errors
                  if e["type"] == "HASH_MISMATCH")
    assert mism == [copies[1].chain_position, copies[4].chain_position]


# ================================================ date-filtered verification

def test_full_and_filtered_verification_pass(funded_wallets):
    db = SessionLocal()
    try:
        full = verify_chain(db)
        assert full["status"] == "VERIFIED"
        assert full["verified_entries"] == full["ledger_total_entries"]
        assert full["failed_checks"] == 0 and full["failed_positions"] == []

        day = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0,
                                                 microsecond=0)
        part = verify_chain(db, start=day)
        assert part["status"] == "VERIFIED"
        assert part["total_entries"] == part["verified_entries"] > 0
        span = part["scope"]["verified_span"]
        if span["from"] > 1:                       # boundary is anchored
            assert part["scope"]["anchor"]["chain_position"] == span["from"] - 1
    finally:
        db.close()


def test_filter_matching_nothing_is_verified_and_empty():
    db = SessionLocal()
    try:
        far = datetime.now(timezone.utc) + timedelta(days=3650)
        res = verify_chain(db, start=far)
        assert res["status"] == "VERIFIED" and res["total_entries"] == 0
        assert res["scope"]["verified_span"] is None
    finally:
        db.close()


def test_date_filtered_slice_detects_tampering_at_boundary(real_entries):
    """The first in-range entry must link to the anchor; a slice built from a
    tampered anchor or a tampered in-range entry fails with exact positions."""
    copies, h, p = real_entries
    errors, *_ = run(copies[2:], copies[1].entry_hash, copies[1].chain_position)
    assert errors == []                              # honest boundary passes
    errors, *_ = run(copies[2:], "9" * 64, copies[1].chain_position)
    assert errors[0]["chain_position"] == copies[2].chain_position
    copies[3].amount += 1
    errors, *_ = run(copies[2:], copies[1].entry_hash, copies[1].chain_position)
    assert [e["chain_position"] for e in errors
            if e["type"] == "HASH_MISMATCH"] == [copies[3].chain_position]


# ============================================================ audit API

def test_audit_requires_authentication(client):
    assert audit_get(client, "verify", user=None).status_code == 401
    assert audit_get(client, "anomalies", user=None).status_code == 401
    assert audit_get(client, "verify", user="  ").status_code == 401


def test_audit_forbidden_for_regular_users(client):
    for path in ("verify", "anomalies"):
        r = audit_get(client, path, user="USER_alice")
        assert r.status_code == 403
        assert r.json()["error"]["type"] == "AUTHORISATION_ERROR"


def test_audit_verify_api_ok(client, funded_wallets):
    r = audit_get(client, "verify")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "VERIFIED" and body["failed_checks"] == 0
    assert body["verified_entries"] == body["total_entries"] > 0
    assert body["errors"] == [] and body["failed_positions"] == []
    assert r.headers["X-Request-ID"].startswith("req_")


def test_audit_verify_with_dates(client, funded_wallets):
    today = datetime.now(timezone.utc).date().isoformat()
    r = audit_get(client, "verify", start_date=today, end_date=today)
    assert r.status_code == 200
    assert r.json()["scope"]["start"].startswith(today)
    # datetime form with Z
    r = audit_get(client, "verify", start_date=f"{today}T00:00:00Z")
    assert r.status_code == 200


@pytest.mark.parametrize("params,code", [
    ({"start_date": "not-a-date"}, 400),
    ({"end_date": "2026-13-45"}, 400),
    ({"start_date": "2026-12-05", "end_date": "2026-12-01"}, 422),
    ({"start_date": "'; DROP TABLE ledger_entries;--"}, 400),
])
def test_audit_verify_rejects_bad_dates(client, params, code):
    r = audit_get(client, "verify", **params)
    assert r.status_code == code
    assert "error" in r.json()


def test_audit_verify_reports_failure_with_409(client, monkeypatch):
    failing = {"status": "FAILED", "errors": [{"type": "HASH_MISMATCH",
               "chain_position": 42, "message": "x"}],
               "failed_positions": [42], "failed_checks": 1}
    monkeypatch.setattr("app.routes.audit.verify_chain",
                        lambda db, s, e: failing)
    r = audit_get(client, "verify")
    assert r.status_code == 409
    assert r.json()["failed_positions"] == [42]


def test_audit_unknown_params_and_method(client):
    assert client.post("/api/v1/audit/verify",
                       headers={"X-User-Id": ADMIN}).status_code == 405
    assert audit_get(client, "nope").status_code == 404


# ===================================================== anomaly detection

def test_anomaly_report_clean_on_valid_ledger(client, funded_wallets):
    r = audit_get(client, "anomalies")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "CLEAN", body["findings"]
    assert body["counts_by_severity"]["CRITICAL"] == 0
    assert "UNBALANCED_JOURNAL" in body["checks"]
    assert "HASH_CHAIN_INTEGRITY" in body["checks"]


def test_anomaly_heuristics_opt_in(client, funded_wallets):
    plain = audit_get(client, "anomalies").json()
    assert "LARGE_ROUND_AMOUNT" not in plain["checks"]
    full = audit_get(client, "anomalies", include_heuristics="true").json()
    assert "LARGE_ROUND_AMOUNT" in full["checks"]


def _sys_account(db, number="SYS-2001"):
    return db.execute(text(
        "SELECT id FROM financial_accounts WHERE account_number=:n"),
        {"n": number}).scalar_one()


_POS = iter(range(900_000_000, 900_100_000))


def _journal(db, tx_type="TEST", status="POSTED", reference_id=None,
             posted=True):
    return db.execute(text("""
        INSERT INTO journal_transactions
          (transaction_type, idempotency_key, created_by, status, posted_at,
           reference_id)
        VALUES (:t, :k, 'anomaly-test', :s,
                CASE WHEN :p THEN now() END, :r) RETURNING journal_id"""),
        {"t": tx_type, "k": f"anom-{uuid.uuid4().hex}", "s": status,
         "p": posted, "r": reference_id}).scalar_one()


def _entry(db, journal_id, account_id, kind, amount, currency="INR", key=None):
    pos = next(_POS)
    db.execute(text("""
        INSERT INTO ledger_entries
          (journal_id, account_id, entry_type, amount, currency, created_by,
           effective_date, hash, previous_hash, idempotency_key, chain_position, metadata)
        OVERRIDING SYSTEM VALUE
        VALUES (:j, :a, :k, :amt, :c, 'anomaly-test', now(), repeat('a', 64), NULL,
                :ik, :pos, '{}')"""),
        {"j": journal_id, "a": account_id, "k": kind, "amt": amount,
         "c": currency, "ik": key or f"anom-e-{uuid.uuid4().hex}", "pos": pos})


def counts(report):
    return {f["check"]: f["count"] for f in report["findings"]}


@pytest.fixture
def rolled_back_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.rollback()
        db.close()


def test_detects_unbalanced_journal(rolled_back_db):
    db = rolled_back_db
    acct = _sys_account(db)
    j = _journal(db)
    _entry(db, j, acct, "DEBIT", "100")
    _entry(db, j, acct, "CREDIT", "90")
    r = detect_anomalies(db)
    assert counts(r)["UNBALANCED_JOURNAL"] == 1
    assert r["status"] == "ANOMALIES_FOUND"
    sample = next(f for f in r["findings"] if f["check"] == "UNBALANCED_JOURNAL")["samples"][0]
    assert sample["journal_id"] == str(j)


def test_detects_currency_mismatch_and_duplicate_keys(rolled_back_db):
    db = rolled_back_db
    acct = _sys_account(db)                       # INR account
    j = _journal(db)
    _entry(db, j, acct, "DEBIT", "5", currency="USD")
    _entry(db, j, acct, "CREDIT", "5", currency="USD")
    assert counts(detect_anomalies(db))["ACCOUNT_CURRENCY_MISMATCH"] == 2
    db.rollback()

    # duplicate idempotency keys are blocked by the UNIQUE constraint itself:
    j = _journal(db)
    _entry(db, j, acct, "DEBIT", "1", key="dup-key")
    with pytest.raises(Exception, match="idempotency_key"):
        _entry(db, j, acct, "CREDIT", "1", key="dup-key")
    db.rollback()


def test_detects_posted_journal_without_entries_and_draft_with_entries(rolled_back_db):
    db = rolled_back_db
    acct = _sys_account(db)
    empty = _journal(db)                            # POSTED, no entries
    unposted = _journal(db, status="DRAFT", posted=False)
    _entry(db, unposted, acct, "DEBIT", "1")
    _entry(db, unposted, acct, "CREDIT", "1")
    nopost = _journal(db, posted=False)             # POSTED without posted_at
    r = detect_anomalies(db)
    c = counts(r)
    assert c["POSTED_JOURNAL_WITHOUT_ENTRIES"] >= 2   # empty + nopost
    assert c["ENTRIES_ON_UNPOSTED_JOURNAL"] == 1
    assert c["POSTED_JOURNAL_WITHOUT_POSTED_AT"] == 1
    ids = {s["journal_id"] for f in r["findings"]
           if f["check"] == "POSTED_JOURNAL_WITHOUT_ENTRIES" for s in f["samples"]}
    assert str(empty) in ids and str(nopost) in ids


def test_detects_suspicious_reversal_patterns(rolled_back_db):
    db = rolled_back_db
    acct = _sys_account(db)
    original = _journal(db)
    _entry(db, original, acct, "DEBIT", "100")
    _entry(db, original, acct, "CREDIT", "100")

    # reversal whose amounts differ from the original
    bad = _journal(db, "REVERSAL", reference_id=original)
    _entry(db, bad, acct, "DEBIT", "40")
    _entry(db, bad, acct, "CREDIT", "40")
    # reversal of a reversal
    _journal(db, "REVERSAL", reference_id=bad)
    c = counts(detect_anomalies(db))
    assert c["REVERSAL_AMOUNT_MISMATCH"] >= 1
    assert c["REVERSAL_OF_REVERSAL"] >= 1


def test_schema_already_blocks_orphan_idempotency_records(rolled_back_db):
    """Why there is no orphan-idempotency check: the FK makes it impossible."""
    db = rolled_back_db
    with pytest.raises(Exception, match="foreign key|violates"):
        db.execute(text("""
            INSERT INTO idempotency_keys
              (user_id, idempotency_key, generation, endpoint, request_hash,
               status, journal_id, expires_at)
            VALUES ('u', :k, 0, '/x', repeat('0',64), 'COMPLETED', :j,
                    now() + interval '1 day')"""),
            {"k": f"k-{uuid.uuid4().hex}", "j": uuid.uuid4()})


def test_detects_reversal_with_missing_original(rolled_back_db):
    db = rolled_back_db
    _journal(db, "REVERSAL", reference_id=uuid.uuid4())
    assert counts(detect_anomalies(db))["REVERSAL_ORIGINAL_MISSING"] == 1


def test_duplicate_reversals_blocked_by_unique_index(rolled_back_db):
    db = rolled_back_db
    original = _journal(db)
    _journal(db, "REVERSAL", reference_id=original)
    with pytest.raises(Exception, match="uq_one_posted_reversal"):
        _journal(db, "REVERSAL", reference_id=original)


def test_anomaly_detection_flags_broken_chain_via_verifier(rolled_back_db):
    db = rolled_back_db
    acct = _sys_account(db)
    j = _journal(db)
    _entry(db, j, acct, "DEBIT", "1")
    _entry(db, j, acct, "CREDIT", "1")
    c = counts(detect_anomalies(db))
    assert c["HASH_CHAIN_INTEGRITY"] >= 1             # bogus hashes/links/gap


def test_anomaly_sampling_is_capped(rolled_back_db):
    db = rolled_back_db
    acct = _sys_account(db)
    for _ in range(4):
        j = _journal(db)
        _entry(db, j, acct, "DEBIT", "3")
    r = detect_anomalies(db, limit=2)
    f = next(x for x in r["findings"] if x["check"] == "UNBALANCED_JOURNAL")
    assert f["count"] >= 4 and len(f["samples"]) == 2


def test_rolled_back_test_data_left_no_trace():
    db = SessionLocal()
    try:
        assert db.execute(text(
            "SELECT COUNT(*) FROM journal_transactions "
            "WHERE created_by='anomaly-test'")).scalar_one() == 0
        assert db.execute(text(
            "SELECT COUNT(*) FROM ledger_entries "
            "WHERE created_by='anomaly-test'")).scalar_one() == 0
        assert verify_ledger_integrity(db)["status"] == "VERIFIED"
    finally:
        db.close()


# ===================================================== audit middleware

@pytest.fixture
def audit_records(caplog):
    caplog.set_level(logging.INFO, logger="novapay.audit")

    def get():
        out = []
        for r in caplog.records:
            if r.name == "novapay.audit":
                out.append(json.loads(r.getMessage()))
        return out
    return get


def test_middleware_logs_structured_record(client, audit_records):
    r = client.get("/api/v1/accounts/1/balance", headers={"X-User-Id": "USER_bob"})
    rec = audit_records()[-1]
    assert rec["event"] == "api_request"
    assert rec["method"] == "GET"
    assert rec["route"] == "/api/v1/accounts/{account_id}/balance"
    assert rec["status"] == r.status_code
    assert rec["request_id"] == r.headers["X-Request-ID"]
    assert rec["actor"] == "USER_bob"
    assert rec["duration_ms"] >= 0
    datetime.fromisoformat(rec["timestamp"])


def test_middleware_logs_errors_and_unmatched(client, audit_records):
    client.get("/api/v1/does-not-exist/secret-id-123")
    rec = audit_records()[-1]
    assert rec["status"] == 404 and rec["route"] == "<unmatched>"
    assert "secret-id-123" not in json.dumps(rec)
    audit_get(client, "verify", user="USER_x")
    assert audit_records()[-1]["status"] == 403


def test_middleware_excludes_sensitive_data(client, audit_records, caplog):
    secret_pw, token = "hunter2-PASSWORD", "Bearer eyJ.SECRET.TOKEN"
    client.post(
        "/api/v1/transactions?api_key=QUERYSECRET",
        json={"transaction_type": "CUSTOMER_DEPOSIT", "password": secret_pw,
              "payload": {"card_number": "4111111111111111"}},
        headers={"X-User-Id": "USER_c", "X-Idempotency-Key": "IDEMKEY-SECRET",
                 "Authorization": token, "Cookie": "session=COOKIESECRET"})
    blob = " ".join(r.getMessage() for r in caplog.records
                    if r.name == "novapay.audit")
    assert blob, "expected an audit record"
    for secret in (secret_pw, token, "SECRET.TOKEN", "QUERYSECRET",
                   "IDEMKEY-SECRET", "COOKIESECRET", "4111111111111111",
                   "postgresql", os.getenv("DATABASE_URL", "x-none"),
                   make_url(os.environ["DATABASE_URL"]).password or "x-none"):
        assert secret not in blob


def test_actor_is_sanitised_against_log_injection(client, audit_records):
    assert sanitise_actor('evil"\n{"event":"x"}') == "evil????event?:?x??"
    assert len(sanitise_actor("A" * 500)) == 64
    assert sanitise_actor("") is None and sanitise_actor(None) is None
    client.get("/api/v1/health", headers={"X-User-Id": "a b\tc"})
    assert audit_records()[-1]["actor"] == "a?b?c"


def test_middleware_failure_never_breaks_request(client, monkeypatch):
    def boom(_msg):
        raise RuntimeError("log sink down")
    monkeypatch.setattr("app.audit_log.audit_logger.info", boom)
    r = client.get("/api/v1/accounts/1/balance", headers={"X-User-Id": "ADMIN_test_reader"})
    assert r.status_code in (200, 404)      # request unaffected
    assert "X-Request-ID" in r.headers


def test_middleware_does_not_alter_responses(client, wallet_factory):
    w, u = wallet_factory(balance="100")
    r = client.get(f"/api/v1/accounts/{w}/balance", headers={"X-User-Id": "ADMIN_test_reader"})
    assert r.status_code == 200 and Decimal(r.json()["balance"]) == Decimal("100")


# ============================================================== the CLI

def _cli(*args, env_extra=None, drop_db_url=False):
    env = os.environ.copy()
    if drop_db_url:
        env.pop("DATABASE_URL", None)
    env.update(env_extra or {})
    return subprocess.run(
        [sys.executable, str(REPO / "scripts" / "verify_hashes.py"), *args],
        capture_output=True, text=True, env=env, timeout=120)


def test_cli_success_exit_code_zero(funded_wallets):
    p = _cli()
    assert p.returncode == 0, p.stdout + p.stderr
    assert "Status:            VERIFIED" in p.stdout
    assert "Failed checks:     0" in p.stdout
    assert "Verified entries:" in p.stdout


def test_cli_json_and_date_filter(funded_wallets):
    today = datetime.now(timezone.utc).date().isoformat()
    p = _cli("--json", "--start-date", today, "--end-date", today)
    assert p.returncode == 0, p.stderr
    body = json.loads(p.stdout)
    assert body["status"] == "VERIFIED" and body["failed_checks"] == 0


def test_cli_bad_arguments_exit_two():
    assert _cli("--start-date", "garbage").returncode == 2
    assert _cli("--start-date", "2026-12-05", "--end-date",
                "2026-12-01").returncode == 2


def test_cli_without_database_url_exits_two():
    p = _cli(drop_db_url=True)
    assert p.returncode == 2 and "DATABASE_URL" in p.stderr


def test_cli_connection_failure_exits_two_and_hides_url():
    bad = "postgresql+psycopg://u:SUPERSECRETPW@127.0.0.1:1/none"
    p = _cli(env_extra={"DATABASE_URL": bad})
    assert p.returncode == 2
    assert "SUPERSECRETPW" not in p.stdout + p.stderr


def test_cli_exit_one_on_integrity_failure(tmp_path):
    """Run the CLI main() in-process with a verifier that reports failure."""
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "verify_hashes_cli", REPO / "scripts" / "verify_hashes.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    failing = {"status": "FAILED", "scope": {"verified_span": None},
               "ledger_total_entries": 3, "total_entries": 3,
               "verified_entries": 2, "failed_checks": 1, "last_position": 3,
               "failed_positions": [2],
               "errors": [{"type": "HASH_MISMATCH", "chain_position": 2,
                           "message": "bad"}]}
    import app.services.audit_service as svc
    orig = svc.verify_chain
    svc.verify_chain = lambda db, s, e: failing
    try:
        assert mod.main([]) == 1
    finally:
        svc.verify_chain = orig


def test_cli_is_read_only(funded_wallets):
    """The CLI must not change the ledger or chain state."""
    db = SessionLocal()
    try:
        before = db.execute(text(
            "SELECT (SELECT COUNT(*) FROM ledger_entries), "
            "(SELECT last_position FROM ledger_chain_state WHERE id=1)")).first()
    finally:
        db.close()
    assert _cli().returncode == 0
    db = SessionLocal()
    try:
        after = db.execute(text(
            "SELECT (SELECT COUNT(*) FROM ledger_entries), "
            "(SELECT last_position FROM ledger_chain_state WHERE id=1)")).first()
    finally:
        db.close()
    assert tuple(before) == tuple(after)
    src = (REPO / "scripts" / "verify_hashes.py").read_text()
    assert "SET TRANSACTION READ ONLY" in src
    assert ".commit(" not in src


# ===================================== existing behaviour is preserved

def test_original_verifier_still_verifies_everything(funded_wallets):
    db = SessionLocal()
    try:
        old = verify_ledger_integrity(db)
        new = verify_chain(db)
        assert old["status"] == new["status"] == "VERIFIED"
        assert old["verified_entries"] == new["verified_entries"]
        assert old["last_hash"] == new["last_hash"]
    finally:
        db.close()
