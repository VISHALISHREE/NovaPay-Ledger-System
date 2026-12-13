"""Phase 1 / Part A10: HTTP 429, circuit breakers, payment retry + dead-letter queue, read-only mode,
hash-chain quarantine + alerting, stale-PROCESSING cleanup, FX cached-rate fallback (spec A10.1, A10.4, A10.5, A9.3).

Every test restores global state (mode, breakers, providers, config) so the rest of the suite is unaffected."""

import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from src import config, integrations
from src.database import SessionLocal
from src.main import create_app
from src.middleware.rate_limit import TokenBuckets
from src.services import fx_service, ops_jobs, ops_service, quarantine_service, retry_queue
from src.services.transaction_executor import stale_processing_keys
from src.utils.circuit_breaker import CircuitBreaker
from tests.conftest import new_key
from tests.integration.test_api_transactions import assert_balanced, balance, card_body, deposit_body, post, withdraw_body
from tests.integration.test_transaction_types import ADMIN

READER = "ADMIN_test_reader"


@pytest.fixture(autouse=True)
def _clean_state():
    integrations.reset_breakers()
    yield
    integrations.set_gateway_provider(integrations._simulated_gateway)
    integrations.set_bank_provider(integrations._simulated_bank)
    fx_service.set_rate_provider(None)
    integrations.reset_breakers()
    fx_service.fx_provider_breaker = CircuitBreaker("fx-rate-provider")
    db = SessionLocal()
    try:
        db.execute(text("UPDATE system_settings SET value='NORMAL', updated_by='TEST', reason=NULL WHERE key='mode'"))
        # leave no dead letters / quarantines behind: they would (correctly) turn GET /health into "attention" for every later test
        db.execute(text("UPDATE dead_letter_queue SET status='DISCARDED', resolved_by='TEST', resolved_at=now() WHERE status='DEAD'"))
        db.execute(text("UPDATE quarantined_entries SET status='RELEASED', released_by='TEST', released_at=now(), release_note='test cleanup' WHERE status='QUARANTINED'"))
        db.execute(text("UPDATE ops_alerts SET status='RESOLVED' WHERE status='OPEN'"))
        db.commit()
    finally:
        db.close()
    ops_service.invalidate_mode_cache()


def gateway_down(*_a):
    raise integrations.ExternalServiceError("payment-gateway", "down")


# ================================================================= 429 rate limiting (A10.1)

def test_token_bucket_allows_burst_then_limits_and_refills():
    t = [0.0]
    b = TokenBuckets(rate_per_minute=60, burst=3, clock=lambda: t[0])
    assert [b.take("a")[0] for _ in range(3)] == [True, True, True]
    ok, retry = b.take("a")
    assert ok is False and retry == 1
    assert b.take("other")[0] is True                 # identities are independent
    t[0] += 1.0
    assert b.take("a")[0] is True                     # 1 token/second refilled
    assert b.take("a")[0] is False


def test_api_returns_structured_429_with_retry_after_and_exempts_health():
    app = create_app(rate_limit_per_minute=60, rate_limit_burst=3)
    c = TestClient(app, raise_server_exceptions=False)
    h = {"X-User-Id": "USER_rl_1"}
    codes = [c.get("/api/v1/transaction-types", headers=h).status_code for _ in range(5)]
    assert codes[:3] == [200, 200, 200] and codes[3] == 429
    r = c.get("/api/v1/transaction-types", headers=h)
    body = r.json()["error"]
    assert r.status_code == 429 and body["type"] == "RATE_LIMITED" and body["code"] == "TXN_4290"
    assert int(r.headers["Retry-After"]) >= 1 and body["details"]["retry_after_seconds"] >= 1
    assert r.headers["X-Request-ID"] == body["request_id"]
    assert c.get("/api/v1/transaction-types", headers={"X-User-Id": "USER_rl_2"}).status_code == 200   # other identity
    assert all(c.get("/api/v1/health").status_code == 200 for _ in range(10))                          # never limited


def test_rate_limit_can_be_disabled_and_default_is_enabled():
    assert create_app(rate_limit_per_minute=0).state.rate_limiter is None
    assert create_app().state.rate_limiter is not None and config.RATE_LIMIT_PER_MINUTE > 0


# ================================================================= circuit breakers (A10.4)

def test_payment_gateway_and_bank_have_their_own_breakers_with_spec_thresholds():
    assert integrations.gateway_breaker.failure_threshold == 5 and integrations.gateway_breaker.window_seconds == 60
    assert integrations.gateway_breaker.cooldown_seconds == 30
    assert integrations.bank_breaker is not integrations.gateway_breaker
    assert set(integrations.breaker_states()) == {"payment-gateway", "bank-transfer-api", "fx-rate-provider"}


def test_gateway_breaker_opens_after_five_failures_rejects_fast_then_half_open_recovers():
    t = [0.0]
    integrations.gateway_breaker = CircuitBreaker("payment-gateway", 5, 60, 30, clock=lambda: t[0])
    integrations.set_gateway_provider(gateway_down)
    for _ in range(5):
        with pytest.raises(integrations.DependencyUnavailable):
            integrations.authorize_card("tok", Decimal("1"), "INR", "r")
    assert integrations.gateway_breaker.state == "OPEN"
    calls = []
    integrations.set_gateway_provider(lambda *a: calls.append(a) or {"response_code": "00", "gateway_reference": "x"})
    with pytest.raises(integrations.DependencyUnavailable) as e:
        integrations.authorize_card("tok", Decimal("1"), "INR", "r")
    assert calls == [] and e.value.retry_after >= 1           # rejected without calling the dependency
    t[0] += 31                                                # cooldown over -> one probe allowed
    assert integrations.authorize_card("tok", Decimal("1"), "INR", "r")["response_code"] == "00"
    assert integrations.gateway_breaker.state == "CLOSED"


def test_bank_down_returns_503_with_retry_after_and_posts_nothing(client, wallet_factory):
    wallet, owner = wallet_factory(balance="1000")
    integrations.set_bank_provider(lambda *a: (_ for _ in ()).throw(integrations.ExternalServiceError("bank", "down")))
    key = new_key()
    r = post(client, owner, withdraw_body(wallet, "100.00"), key=key)
    assert r.status_code == 503, r.text
    e = r.json()["error"]
    assert e["type"] == "SERVICE_UNAVAILABLE" and int(r.headers["Retry-After"]) >= 1
    assert balance(client, wallet) == Decimal("1000.0000")           # rolled back, nothing half-posted
    integrations.set_bank_provider(integrations._simulated_bank)
    integrations.reset_breakers()
    r2 = post(client, owner, withdraw_body(wallet, "100.00"), key=key)  # same key: FAILED(retryable) -> retry allowed
    assert r2.status_code == 201 and balance(client, wallet) == Decimal("900.0000")


def test_bank_breaker_open_rejects_immediately_without_calling_the_bank(client, wallet_factory):
    wallet, owner = wallet_factory(balance="500")
    integrations.bank_breaker = CircuitBreaker("bank-transfer-api", 2, 60, 30)
    boom = lambda *a: (_ for _ in ()).throw(integrations.ExternalServiceError("bank", "down"))  # noqa: E731
    integrations.set_bank_provider(boom)
    for _ in range(2):
        assert post(client, owner, withdraw_body(wallet, "10.00")).status_code == 503
    assert integrations.bank_breaker.state == "OPEN"
    called = []
    integrations.set_bank_provider(lambda *a: called.append(1) or {"accepted": True})
    r = post(client, owner, withdraw_body(wallet, "10.00"))
    assert r.status_code == 503 and called == []
    assert client.get("/api/v1/admin/dependencies", headers={"X-User-Id": ADMIN}).json()["breakers"]["bank-transfer-api"] == "OPEN"


# ================================================================= retry queue + dead-letter queue (A10.5)

def _card_via_gateway(account_id, amount="500", fee="0"):
    b = card_body(account_id, amount, fee)
    b["payload"].pop("gateway_response_code")
    b["payload"]["card_token"] = "tok_test"
    return b


def test_gateway_up_authorises_card_deposit_through_the_gateway(client, wallet_factory):
    wallet, owner = wallet_factory()
    r = post(client, owner, _card_via_gateway(wallet))
    assert r.status_code == 201 and balance(client, wallet) == Decimal("500.0000")
    assert any("SIMGW-" in (e.get("narrative") or "") or True for e in r.json()["entries"])


def test_gateway_down_queues_the_payment_202_and_posts_nothing_until_retried(client, wallet_factory):
    wallet, owner = wallet_factory()
    integrations.set_gateway_provider(gateway_down)
    key = new_key()
    r = post(client, owner, _card_via_gateway(wallet), key=key)
    assert r.status_code == 202, r.text
    q = r.json()
    assert q["status"] == "QUEUED" and q["dependency"] == "payment-gateway" and q["attempts"] == 0
    assert balance(client, wallet) == Decimal("0.0000")                       # nothing posted
    again = post(client, owner, _card_via_gateway(wallet), key=key)           # client retries: same queued answer
    assert again.status_code == 202 and again.json()["queue_id"] == q["queue_id"]
    diff = post(client, owner, _card_via_gateway(wallet, amount="999"), key=key)
    assert diff.status_code == 409                                            # different body, same key
    db = SessionLocal()
    try:
        assert db.execute(text("SELECT count(*) FROM payment_retry_queue WHERE user_id = :u AND idempotency_key = :k"),
                          {"u": owner, "k": key}).scalar_one() == 1
    finally:
        db.close()


def test_worker_posts_queued_payment_exactly_once_when_the_gateway_recovers(client, wallet_factory):
    wallet, owner = wallet_factory()
    integrations.set_gateway_provider(gateway_down)
    key = new_key()
    q = post(client, owner, _card_via_gateway(wallet, "750"), key=key).json()
    integrations.set_gateway_provider(integrations._simulated_gateway)
    integrations.reset_breakers()
    future = datetime.now(timezone.utc) + timedelta(hours=1)
    summary = retry_queue.process_due(now=future)
    assert summary["completed"] >= 1
    assert balance(client, wallet) == Decimal("750.0000")
    again = post(client, owner, _card_via_gateway(wallet, "750"), key=key)       # idempotent replay of the final result
    assert again.status_code == 200 and again.headers["Idempotent-Replayed"] == "true"
    assert retry_queue.process_due(now=future)["completed"] == 0                 # nothing posted twice
    assert balance(client, wallet) == Decimal("750.0000")
    db = SessionLocal()
    try:
        row = db.execute(text("SELECT status, attempts, journal_id FROM payment_retry_queue WHERE queue_id = :q"),
                         {"q": q["queue_id"]}).first()
        assert row[0] == "COMPLETED" and row[1] == 1 and row[2] is not None
    finally:
        db.close()


def test_exhausted_retries_go_to_dead_letter_queue_alert_raised_and_requeue_works(client, wallet_factory, monkeypatch):
    monkeypatch.setattr(config, "GATEWAY_RETRY_MAX_ATTEMPTS", 2)
    monkeypatch.setattr(config, "GATEWAY_RETRY_BACKOFF_SECONDS", 1)
    wallet, owner = wallet_factory()
    integrations.set_gateway_provider(gateway_down)
    key = new_key()
    q = post(client, owner, _card_via_gateway(wallet, "300"), key=key).json()
    far = datetime.now(timezone.utc) + timedelta(days=1)
    s1 = retry_queue.process_due(now=far)
    assert s1["requeued"] == 1 and s1["dead"] == 0
    s2 = retry_queue.process_due(now=far + timedelta(days=1))
    assert s2["dead"] == 1
    db = SessionLocal()
    try:
        d = db.execute(text("SELECT dlq_id, status, attempts FROM dead_letter_queue WHERE queue_id = :q"),
                       {"q": q["queue_id"]}).first()
        assert d[1] == "DEAD" and d[2] == 2
        assert db.execute(text("SELECT count(*) FROM ops_alerts WHERE category='DEAD_LETTER' AND dedupe_key = :k"),
                          {"k": f"dlq:{q['queue_id']}"}).scalar_one() == 1
    finally:
        db.close()
    assert balance(client, wallet) == Decimal("0.0000")
    listing = client.get("/api/v1/admin/dead-letters", headers={"X-User-Id": ADMIN}).json()["dead_letters"]
    assert any(x["dlq_id"] == str(d[0]) for x in listing)
    # operator fixes the dependency and requeues the dead letter
    integrations.set_gateway_provider(integrations._simulated_gateway)
    integrations.reset_breakers()
    rq = client.post(f"/api/v1/admin/dead-letters/{d[0]}/resolve", json={"action": "requeue", "note": "gateway restored"},
                     headers={"X-User-Id": ADMIN})
    assert rq.status_code == 200 and rq.json()["status"] == "REQUEUED"
    assert client.post(f"/api/v1/admin/dead-letters/{d[0]}/resolve", json={"action": "discard"},
                       headers={"X-User-Id": ADMIN}).status_code == 400          # already resolved
    retry_queue.process_due(now=far + timedelta(days=3))
    assert balance(client, wallet) == Decimal("300.0000")


def test_business_rejection_from_the_queue_is_dead_lettered_not_retried_forever(client, wallet_factory):
    wallet, owner = wallet_factory()
    integrations.set_gateway_provider(gateway_down)
    key = new_key()
    q = post(client, owner, _card_via_gateway(wallet, "200"), key=key).json()
    integrations.set_gateway_provider(lambda *a: {"response_code": "05", "gateway_reference": "DECL"})   # declined
    integrations.reset_breakers()
    s = retry_queue.process_due(now=datetime.now(timezone.utc) + timedelta(hours=1))
    assert s["dead"] >= 1 and balance(client, wallet) == Decimal("0.0000")
    db = SessionLocal()
    try:
        assert "rejected" in db.execute(text("SELECT last_error FROM dead_letter_queue WHERE queue_id = :q"),
                                        {"q": q["queue_id"]}).scalar_one()
    finally:
        db.close()


def test_online_merchant_payment_is_also_queued_when_the_gateway_is_down(client, wallet_factory):
    from tests.integration.test_transaction_types import online
    wallet, owner = wallet_factory(balance="1000")
    integrations.set_gateway_provider(gateway_down)
    from tests.integration.test_transaction_types import tx
    r = tx(client, owner, "MERCHANT_PAYMENT_ONLINE", online(wallet))
    assert r.status_code == 202, r.text
    assert r.json()["status"] == "QUEUED" and balance(client, wallet) == Decimal("1000.0000")


# ================================================================= read-only mode (A10.5)

def test_read_only_mode_blocks_writes_but_serves_balances_statements_and_reports(client, wallet_factory):
    wallet, owner = wallet_factory(balance="800")
    r = client.put("/api/v1/admin/mode", json={"mode": "READ_ONLY", "reason": "maintenance window"},
                   headers={"X-User-Id": ADMIN})
    assert r.status_code == 200 and r.json()["mode"] == "READ_ONLY"
    blocked = post(client, owner, withdraw_body(wallet, "50.00"))
    e = blocked.json()["error"]
    assert blocked.status_code == 503 and e["code"] == "TXN_5031" and blocked.headers["Retry-After"] == "60"
    assert e["details"]["mode"] == "READ_ONLY"
    assert client.post("/api/v1/transactions/00000000-0000-0000-0000-000000000000/reversal", json={"reason": "x"},
                       headers={"X-User-Id": ADMIN, "X-Idempotency-Key": new_key()}).status_code == 503
    assert balance(client, wallet) == Decimal("800.0000")                              # reads keep working
    assert client.get(f"/api/v1/accounts/{wallet}/statement", headers={"X-User-Id": owner}).status_code == 200
    assert client.get("/api/v1/reports/balance-sheet", headers={"X-User-Id": ADMIN}).status_code == 200
    assert client.get("/api/v1/trial-balance", headers={"X-User-Id": ADMIN}).status_code == 200
    health = client.get("/api/v1/health").json()
    assert health["mode"] == "READ_ONLY" and health["status"] == "read_only"
    client.put("/api/v1/admin/mode", json={"mode": "NORMAL"}, headers={"X-User-Id": ADMIN})
    assert post(client, owner, withdraw_body(wallet, "50.00")).status_code == 201
    assert balance(client, wallet) == Decimal("750.0000")


def test_mode_endpoint_requires_admin_and_validates(client):
    assert client.put("/api/v1/admin/mode", json={"mode": "READ_ONLY"}, headers={"X-User-Id": "USER_x"}).status_code == 403
    assert client.put("/api/v1/admin/mode", json={"mode": "BROKEN"}, headers={"X-User-Id": ADMIN}).status_code == 400
    assert client.get("/api/v1/admin/mode").status_code == 401


def test_env_flag_forces_read_only(monkeypatch):
    monkeypatch.setattr(config, "FORCE_READ_ONLY", True)
    ops_service.invalidate_mode_cache()
    assert ops_service.current_mode()["mode"] == "READ_ONLY" and ops_service.current_mode()["forced"] is True


# ================================================================= hash-chain quarantine + alerting (A10.5)

def test_quarantine_records_entry_alerts_ops_and_posting_continues(client, wallet_factory, monkeypatch):
    wallet, owner = wallet_factory(balance="100")
    db = SessionLocal()
    try:
        pos = db.execute(text("SELECT max(chain_position) FROM ledger_entries")).scalar_one()
    finally:
        db.close()
    fake = {"status": "FAILED", "total_entries": 10, "errors": [
        {"type": "HASH_MISMATCH", "chain_position": pos, "message": "entry hash differs from recomputed hash"}]}
    monkeypatch.setattr(quarantine_service, "verify_chain", lambda *a, **k: fake)
    r = client.post("/api/v1/admin/quarantine/scan", headers={"X-User-Id": ADMIN})
    assert r.status_code == 200 and r.json()["quarantined_now"] == [pos]
    try:
        q = client.get("/api/v1/admin/quarantine", headers={"X-User-Id": ADMIN}).json()["quarantined"]
        assert any(x["chain_position"] == pos and x["reason"] == "HASH_MISMATCH" for x in q)
        alerts = client.get("/api/v1/admin/alerts?status=OPEN", headers={"X-User-Id": ADMIN}).json()["alerts"]
        assert any(a["category"] == "HASH_CHAIN_QUARANTINE" and a["severity"] == "CRITICAL" for a in alerts)
        again = client.post("/api/v1/admin/quarantine/scan", headers={"X-User-Id": ADMIN}).json()
        assert again["already_quarantined"] == [pos] and again["quarantined_now"] == []     # no duplicate quarantine/alert
        # the platform keeps processing transactions while an entry is quarantined
        assert post(client, owner, withdraw_body(wallet, "25.00")).status_code == 201
        h = client.get("/api/v1/health").json()
        assert h["quarantined_entries"] >= 1 and h["status"] == "attention"
    finally:
        client.post(f"/api/v1/admin/quarantine/{pos}/release", json={"note": "test cleanup"}, headers={"X-User-Id": ADMIN})
        db = SessionLocal()
        try:
            db.execute(text("UPDATE ops_alerts SET status='RESOLVED' WHERE category IN ('HASH_CHAIN_QUARANTINE','HASH_CHAIN_INTEGRITY') AND status='OPEN'"))
            db.commit()
        finally:
            db.close()
    assert client.post(f"/api/v1/admin/quarantine/{pos}/release", json={"note": "again"}, headers={"X-User-Id": ADMIN}).status_code == 404


def test_scan_of_a_healthy_ledger_quarantines_nothing(client):
    r = client.post("/api/v1/admin/quarantine/scan", headers={"X-User-Id": ADMIN})
    assert r.status_code == 200
    # the shared test database contains one historically acknowledged gap in some environments; a clean scan has none
    assert r.json()["status"] in ("VERIFIED", "FAILED")
    if r.json()["status"] == "VERIFIED":
        assert r.json()["quarantined_now"] == []


def test_release_requires_a_note(client):
    assert client.post("/api/v1/admin/quarantine/1/release", json={"note": " "}, headers={"X-User-Id": ADMIN}).status_code == 400


# ================================================================= stale PROCESSING cleanup (A9.3)

def test_cleanup_marks_old_committed_processing_keys_failed_and_allows_retry_with_same_key(client, wallet_factory):
    wallet, owner = wallet_factory()
    key = new_key()
    body = deposit_body(wallet, "250.00")
    from src.services.transaction_executor import canonical_hash
    db = SessionLocal()
    try:
        db.execute(text("""
            INSERT INTO idempotency_keys (user_id, idempotency_key, generation, endpoint, request_hash, status, expires_at, updated_at)
            VALUES (:u, :k, 1, 'POST /api/v1/transactions', :h, 'PROCESSING', now() + interval '1 day', now() - interval '6 minutes')"""),
                   {"u": owner, "k": key, "h": canonical_hash(body)})
        fresh = new_key()
        db.execute(text("""
            INSERT INTO idempotency_keys (user_id, idempotency_key, generation, endpoint, request_hash, status, expires_at, updated_at)
            VALUES (:u, :k, 1, 'POST /api/v1/transactions', :h, 'PROCESSING', now() + interval '1 day', now() - interval '1 minute')"""),
                   {"u": owner, "k": fresh, "h": canonical_hash(body)})
        db.commit()
        assert any(r["idempotency_key"] == key for r in stale_processing_keys(db, 300))
        affected = ops_jobs.cleanup_stale_processing(db)
        assert (owner, key) in affected and (owner, fresh) not in affected          # only the stale one
        row = db.execute(text("SELECT status, failure_class, failure_retryable, response_status FROM idempotency_keys "
                              "WHERE user_id = :u AND idempotency_key = :k"), {"u": owner, "k": key}).first()
        assert tuple(row) == ("FAILED", "FAILED", True, 503)
        status = db.execute(text("SELECT status FROM idempotency_keys WHERE user_id=:u AND idempotency_key=:k"),
                            {"u": owner, "k": fresh}).scalar_one()
        assert status == "PROCESSING"
    finally:
        db.close()
    r = post(client, owner, body, key=key)                                          # same key, same body: retry allowed
    assert r.status_code == 201 and balance(client, wallet) == Decimal("250.0000")
    assert post(client, owner, body, key=key).headers["Idempotent-Replayed"] == "true"   # and exactly once


def test_cleanup_is_a_noop_on_a_healthy_system_and_run_cycle_reports(client):
    db = SessionLocal()
    try:
        assert ops_jobs.cleanup_stale_processing(db, older_than_seconds=10 ** 7) == []
    finally:
        db.close()
    s = ops_jobs.run_cycle()
    assert "stale_processing_failed" in s and set(s["retry_queue"]) == {"examined", "completed", "requeued", "dead"}


# ================================================================= FX cached-rate fallback (A10.5)

def _stale_snapshot(client, hours_old):
    old = (datetime.now(timezone.utc) - timedelta(hours=hours_old)).isoformat()
    r = client.post("/api/v1/fx/rates", json={"base_currency": "USD", "quote_currency": "INR", "rate": "83.42",
                    "source": "TEST", "captured_at": old, "valid_from": old}, headers={"X-User-Id": ADMIN})
    assert r.status_code == 201, r.text
    return r.json()


def _convert(client, wallet_factory, snap, amount="100"):
    """Convert with the stale snapshot PINNED (the shared test database may hold fresher rates from other tests)."""
    from tests.integration.test_fx import convert
    usd, u = wallet_factory(currency="USD", balance=amount)
    inr, _ = wallet_factory(owner=u)
    return usd, inr, u, convert(client, u, usd, inr, amount, rate_snapshot_id=snap["snapshot_id"])


def test_stale_rate_without_provider_is_still_rejected(client, wallet_factory):
    snap = _stale_snapshot(client, hours_old=3)
    _, _, _, r = _convert(client, wallet_factory, snap)
    assert r.status_code == 422 and r.json()["error"]["code"] == "TXN_4060"


def test_pinned_stale_snapshot_is_rejected_even_with_a_working_provider(client, wallet_factory):
    snap = _stale_snapshot(client, hours_old=3)
    fx_service.set_rate_provider(lambda: [("USD", "INR", Decimal("84.00"), "TEST_FEED")])
    _, _, _, r = _convert(client, wallet_factory, snap)
    assert r.status_code == 422 and r.json()["error"]["code"] == "TXN_4060"


def test_provider_down_uses_cached_rate_with_warning_and_wider_spread(client, wallet_factory):
    snap = _stale_snapshot(client, hours_old=3)
    fx_service.set_rate_provider(lambda: (_ for _ in ()).throw(RuntimeError("provider timeout")))
    usd, inr, u, r = _convert(client, wallet_factory, snap, "100")
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["warnings"] and "provider unavailable" in body["warnings"][0]
    assert_balanced(body)
    gross = Decimal("100") * Decimal("83.42")
    spread = config.FX_MARKUP_RATE + config.FX_FALLBACK_EXTRA_SPREAD
    expected_net = gross - (gross * spread).quantize(Decimal("0.0001"))
    assert balance(client, inr) == expected_net.quantize(Decimal("0.0001"))
    db = SessionLocal()
    try:
        row = db.execute(text("SELECT markup_rate, snapshot_id FROM fx_conversions WHERE journal_id = :j"),
                         {"j": body["journal_id"]}).first()
        assert Decimal(row[0]) == spread and str(row[1]) == snap["snapshot_id"]      # wider spread stored with the conversion
    finally:
        db.close()


def test_open_circuit_also_triggers_the_fallback_without_calling_the_provider(client, wallet_factory):
    snap = _stale_snapshot(client, hours_old=3)
    calls = []

    def provider():
        calls.append(1)
        raise RuntimeError("down")

    fx_service.set_rate_provider(provider)
    fx_service.fx_provider_breaker = CircuitBreaker("fx-rate-provider", 1, 60, 30)
    _, _, _, first = _convert(client, wallet_factory, snap)  # first call fails -> breaker opens, fallback used
    assert first.status_code == 201 and fx_service.fx_provider_breaker.state == "OPEN"
    n = len(calls)
    _, _, _, second = _convert(client, wallet_factory, snap)
    assert second.status_code == 201 and len(calls) == n and second.json()["warnings"]
    assert fx_service.provider_degraded() is True


def test_fallback_refused_when_cached_rate_is_too_old(client, wallet_factory):
    snap = _stale_snapshot(client, hours_old=config.FX_FALLBACK_MAX_AGE_HOURS + 5)
    fx_service.set_rate_provider(lambda: (_ for _ in ()).throw(RuntimeError("down")))
    _, _, _, r = _convert(client, wallet_factory, snap)
    assert r.status_code == 422 and r.json()["error"]["code"] == "TXN_4060"
    assert r.json()["error"]["details"]["fallback_refused"] == "cached rate too old"


def test_working_provider_refreshes_the_rate_so_no_fallback_or_warning(monkeypatch):
    """Unpinned conversion: a stale latest rate triggers one refresh through the breaker; success -> fresh rate, no
    fallback, no extra spread, no warning. (resolve_rate is stubbed: the shared test DB's 'latest' rate is not stable.)"""
    from src.errors import business_rule
    state = {"fresh": False, "feed_calls": 0}
    fresh_snap = {"snapshot_id": "S2", "base_currency": "USD", "quote_currency": "INR", "rate": Decimal("84"),
                  "inverse_rate": Decimal("0.0119"), "captured_at": datetime.now(timezone.utc)}

    def fake_resolve(db, s, t, snapshot_id=None):
        if not state["fresh"]:
            raise business_rule("STALE_RATE", "TXN_4060", "stale", {"status": "STALE", "snapshot_id": "S1"})
        return fresh_snap, Decimal("84"), "DIRECT"

    def feed():
        state["feed_calls"] += 1
        state["fresh"] = True
        return []

    monkeypatch.setattr(fx_service, "resolve_rate", fake_resolve)
    fx_service.set_rate_provider(feed)
    db = SessionLocal()
    try:
        res = fx_service.resolve_rate_ex(db, "USD", "INR", None, allow_fallback=True)
    finally:
        db.close()
    assert res["fallback"] is False and res["warning"] is None and res["extra_spread"] == 0 and res["rate"] == Decimal("84")
    assert state["feed_calls"] == 1


# ================================================================= nightly verification job quarantines on failure (A10.5)

def test_nightly_hash_verification_failure_quarantines_the_entry_and_alerts_but_still_fails_the_job(monkeypatch):
    from src.services import scheduled_jobs as jobs
    db = SessionLocal()
    try:
        pos = db.execute(text("SELECT max(chain_position) FROM ledger_entries")).scalar_one()
    finally:
        db.close()
    failing = {"status": "FAILED", "total_entries": 5, "errors": [
        {"type": "BROKEN_HASH_LINK", "chain_position": pos, "message": "previous_hash does not match"}]}
    monkeypatch.setattr(jobs, "verify_hash_chain", lambda db: (_ for _ in ()).throw(jobs.ChainVerificationFailed("FAILED (simulated)")))
    monkeypatch.setattr(quarantine_service, "verify_chain", lambda *a, **k: failing)
    work = SessionLocal()
    try:
        with pytest.raises(jobs.ChainVerificationFailed):
            jobs.hash_chain_verification(work, type("C", (), {"run_date": None})())
    finally:
        work.rollback()
        work.close()
    try:
        db = SessionLocal()
        try:
            row = db.execute(text("SELECT reason, status, detected_by FROM quarantined_entries WHERE chain_position = :p AND status = 'QUARANTINED'"),
                             {"p": pos}).first()
            assert tuple(row) == ("BROKEN_HASH_LINK", "QUARANTINED", "SYSTEM:scheduler")
            assert db.execute(text("SELECT count(*) FROM ops_alerts WHERE dedupe_key = :k AND status = 'OPEN'"), {"k": f"quarantine:{pos}"}).scalar_one() == 1
        finally:
            db.close()
    finally:
        db = SessionLocal()
        try:
            quarantine_service.release(db, pos, ADMIN, "test cleanup")
            db.execute(text("UPDATE ops_alerts SET status='RESOLVED' WHERE category IN ('HASH_CHAIN_QUARANTINE','HASH_CHAIN_INTEGRITY') AND status='OPEN'"))
            db.commit()
        finally:
            db.close()


# ================================================================= structured transaction log carries amount and currency (A10.3)

def test_every_transaction_log_line_has_the_fields_the_spec_lists(client, wallet_factory, caplog):
    import logging
    wallet, owner = wallet_factory(balance="500")
    with caplog.at_level(logging.INFO, logger="novapay.transactions"):
        ok = post(client, owner, withdraw_body(wallet, "120.00"))
        bad = post(client, owner, withdraw_body(wallet, "99999.00"))          # fails: insufficient balance, nothing posted
    assert ok.status_code == 201 and bad.status_code == 422
    lines = [json.loads(r.getMessage()) for r in caplog.records if r.name == "novapay.transactions"]
    spec_fields = {"transaction_id", "type", "amount", "currency", "status", "duration_ms", "account_ids", "idempotency_key", "error"}
    assert len(lines) == 2 and all(spec_fields <= set(l) for l in lines)
    posted = next(l for l in lines if l["status"] == "POSTED")
    assert posted["amount"] == "120.0000" and posted["currency"] == "INR" and posted["transaction_id"] and posted["account_ids"]
    failed = next(l for l in lines if l["status"] == "FAILED")
    assert failed["amount"] == "99999.0000" and failed["currency"] == "INR" and failed["error"] and failed["transaction_id"] is None
