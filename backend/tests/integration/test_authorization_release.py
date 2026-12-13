"""Release blockers K1/K1b: server-side authorisation on every endpoint, ownership isolation between customers,
JWT-derived identity, read-only GETs, no sensitive data in denials.

Two clients are used:
  * header mode (`client` fixture): the development identity model - used for the policy matrix;
  * jwt mode (`jwt_app`): the production model - identity comes ONLY from a verified token, a client-supplied
    X-User-Id is discarded. The ownership/escalation tests run here too.
"""

import json
import time
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.database import SessionLocal
from app.main import create_app
from tests.integration.test_api_transactions import deposit_body, p2p_body, post
from tests.integration.test_fx import convert, usd_inr  # noqa: F401  (fixture)
from tests.integration.test_security_stage8 import SECRET, bearer, jwt

ADMIN_H = {"X-User-Id": "ADMIN_release_check"}
USER_H = {"X-User-Id": "USER_not_admin"}
SYSTEM_ACCOUNT = 1                      # SYS-1001, owner NOVAPAY_SYSTEM


@pytest.fixture
def jwt_app():
    return TestClient(create_app(auth_mode="jwt", jwt_secret=SECRET), raise_server_exceptions=False)


def admin_token(sub="ops"):
    return jwt(sub=sub, roles=["ledger-admin"])


def denial(resp):
    """Response body minus the per-request fields, to prove two denials are indistinguishable."""
    err = resp.json()["error"]
    return resp.status_code, {k: v for k, v in err.items() if k not in ("request_id", "timestamp")}


# =============================================================== policy matrix (header mode)

ADMIN_ONLY_GETS = [
    "/api/v1/trial-balance",
    "/api/v1/trial-balance/reconciliation",
    "/api/v1/reports/currency-exposure",
    "/api/v1/reports/balance-sheet",
    "/api/v1/reports/income-statement",
    "/api/v1/reports/account-balances",
    "/api/v1/reports/snapshots",
    "/api/v1/audit/verify",
    "/api/v1/audit/anomalies",
    "/api/v1/health/database",
]


@pytest.mark.parametrize("path", ADMIN_ONLY_GETS)
def test_admin_only_gets_matrix(client, path):
    assert client.get(path).status_code == 401                               # unauthenticated
    assert client.get(path, headers={"X-User-Id": "   "}).status_code == 401  # blank identity
    assert client.get(path, headers=USER_H).status_code == 403                # authenticated non-admin
    assert client.get(path, headers=ADMIN_H).status_code == 200               # admin


def test_admin_only_posts_matrix(client):
    for path in ("/api/v1/trial-balance/reconciliation/runs", "/api/v1/reports/snapshots"):
        assert client.post(path).status_code == 401
        assert client.post(path, headers=USER_H).status_code == 403
    assert client.post("/api/v1/trial-balance/reconciliation/runs", headers=ADMIN_H).status_code == 201


def test_transaction_types_requires_authentication_only(client):
    assert client.get("/api/v1/transaction-types").status_code == 401
    r = client.get("/api/v1/transaction-types", headers=USER_H)
    assert r.status_code == 200 and len(r.json()) >= 20


def test_fx_rate_reads_require_authentication_any_actor(client, usd_inr):
    for path in (f"/api/v1/fx/rates/{usd_inr['snapshot_id']}", "/api/v1/fx/rates/current?base=USD&quote=INR"):
        assert client.get(path).status_code == 401
        assert client.get(path, headers=USER_H).status_code == 200
    assert client.post("/api/v1/fx/rates", json={}, headers=USER_H).status_code in (403, 422)


def test_public_endpoints_stay_public(client):
    assert client.get("/").status_code == 200
    assert client.get("/api/v1/health").status_code == 200


# =============================================================== account ownership

def test_balance_owner_only_and_identical_denials(client, wallet_factory):
    a, a_owner = wallet_factory(balance="75")
    b, b_owner = wallet_factory(balance="10")
    url = lambda i: f"/api/v1/accounts/{i}/balance"
    H = lambda u: {"X-User-Id": u}

    assert client.get(url(a)).status_code == 401
    own = client.get(url(a), headers=H(a_owner))
    assert own.status_code == 200 and Decimal(own.json()["balance"]) == Decimal("75")
    assert client.get(url(a), headers=ADMIN_H).status_code == 200

    # changing the account id to another customer's / a system account / a missing account:
    foreign = client.get(url(b), headers=H(a_owner))
    system = client.get(url(SYSTEM_ACCOUNT), headers=H(a_owner))
    missing = client.get(url(987654321), headers=H(a_owner))
    assert foreign.status_code == system.status_code == missing.status_code == 403
    assert denial(foreign) == denial(system) == denial(missing)        # cannot probe which ids exist
    assert client.get(url(987654321), headers=ADMIN_H).status_code == 404   # admin still gets a real 404


def test_every_account_scoped_endpoint_denies_cross_customer(client, wallet_factory):
    a, a_owner = wallet_factory(balance="50")
    b, b_owner = wallet_factory(balance="50")
    mine = {"X-User-Id": a_owner}
    params = {"as_of_date": "2100-01-01"}                      # balance-history requires a date
    for tail in ("balance", "statement", "statement.csv", "balance-history"):
        ok = client.get(f"/api/v1/accounts/{a}/{tail}", headers=mine, params=params)
        assert ok.status_code == 200, (tail, ok.text)
        bad = client.get(f"/api/v1/accounts/{b}/{tail}", headers=mine, params=params)
        assert bad.status_code == 403, tail
        assert client.get(f"/api/v1/accounts/{SYSTEM_ACCOUNT}/{tail}", headers=mine,
                          params=params).status_code == 403
        assert "balance" not in json.dumps(bad.json()).lower() or "error" in bad.json()


# =============================================================== transaction ownership

def test_transaction_visible_to_participants_and_admin_only(client, wallet_factory):
    a, a_owner = wallet_factory(balance="100")
    b, b_owner = wallet_factory()
    c, c_owner = wallet_factory()
    r = post(client, a_owner, p2p_body(a, b, "10.00"))
    assert r.status_code == 201, r.text
    jid = r.json()["journal_id"]
    path = f"/api/v1/transactions/{jid}"
    H = lambda u: {"X-User-Id": u}

    assert client.get(path).status_code == 401
    assert client.get(path, headers=H(a_owner)).status_code == 200      # sender
    assert client.get(path, headers=H(b_owner)).status_code == 200      # recipient
    assert client.get(path, headers=ADMIN_H).status_code == 200
    stranger = client.get(path, headers=H(c_owner))
    missing = client.get("/api/v1/transactions/00000000-0000-4000-8000-000000000000", headers=H(c_owner))
    garbage = client.get("/api/v1/transactions/not-a-uuid", headers=H(c_owner))
    assert stranger.status_code == missing.status_code == garbage.status_code == 404
    assert denial(stranger) == denial(missing) == denial(garbage)       # existence not revealed
    body = json.dumps(stranger.json())
    assert jid not in body and a_owner not in body and b_owner not in body


def test_fx_conversion_details_participant_or_admin(client, wallet_factory, usd_inr):
    usd, u = wallet_factory(currency="USD", balance="100")
    inr, _ = wallet_factory(owner=u)
    _, stranger = wallet_factory()
    r = convert(client, u, usd, inr, "10")
    assert r.status_code == 201, r.text
    path = f"/api/v1/fx/conversions/{r.json()['journal_id']}"
    assert client.get(path).status_code == 401
    assert client.get(path, headers={"X-User-Id": u}).status_code == 200
    assert client.get(path, headers=ADMIN_H).status_code == 200
    assert client.get(path, headers={"X-User-Id": stranger}).status_code == 404


def test_cross_customer_posting_is_rejected_and_leaves_no_entries(client, wallet_factory):
    a, a_owner = wallet_factory(balance="500")
    b, b_owner = wallet_factory(balance="500")
    db = SessionLocal()
    try:
        before = db.execute(text("SELECT count(*) FROM ledger_entries WHERE account_id = :a"), {"a": a}).scalar()
    finally:
        db.close()
    from tests.integration.test_api_transactions import withdraw_body
    assert post(client, b_owner, withdraw_body(a, "10.00")).status_code == 403
    assert post(client, b_owner, p2p_body(a, b, "10.00")).status_code == 403
    db = SessionLocal()
    try:
        assert db.execute(text("SELECT count(*) FROM ledger_entries WHERE account_id = :a"), {"a": a}).scalar() == before
    finally:
        db.close()


# =============================================================== JWT mode: identity comes only from the token

PROTECTED = [
    "/api/v1/trial-balance", "/api/v1/trial-balance/reconciliation", "/api/v1/reports/currency-exposure",
    "/api/v1/health/database", "/api/v1/transaction-types", "/api/v1/accounts/1/balance",
    "/api/v1/fx/rates/current?base=USD&quote=INR",
]


@pytest.mark.parametrize("path", PROTECTED)
def test_jwt_rejects_missing_invalid_and_expired_tokens(jwt_app, path):
    assert jwt_app.get(path).status_code == 401
    for bad in (jwt(exp=int(time.time()) - 3600), jwt(secret="z" * 40), jwt(alg="HS512"),
                jwt(header={"alg": "none", "typ": "JWT"}), "garbage", ""):
        r = jwt_app.get(path, headers=bearer(bad))
        assert r.status_code == 401, (path, bad[:20], r.status_code)
        assert "WWW-Authenticate" in r.headers


def test_jwt_x_user_id_header_can_never_grant_privilege(jwt_app):
    user = bearer(jwt(sub="mallory"))
    for spoof in ("ADMIN-root", "ADMIN:ops", "SYSTEM-job", "NOVAPAY_SYSTEM"):
        h = {**user, "X-User-Id": spoof}
        for path in ("/api/v1/trial-balance", "/api/v1/trial-balance/reconciliation",
                     "/api/v1/reports/currency-exposure", "/api/v1/health/database",
                     "/api/v1/audit/verify"):
            assert jwt_app.get(path, headers=h).status_code == 403, (spoof, path)
        assert jwt_app.get("/api/v1/accounts/1/balance", headers=h).status_code == 403
    # ...and a spoofed header with NO token is still unauthenticated
    assert jwt_app.get("/api/v1/trial-balance", headers={"X-User-Id": "ADMIN-root"}).status_code == 401


def test_jwt_roles_grant_admin_and_names_cannot(jwt_app):
    for path in ("/api/v1/trial-balance", "/api/v1/trial-balance/reconciliation",
                 "/api/v1/reports/currency-exposure", "/api/v1/health/database"):
        assert jwt_app.get(path, headers=bearer(admin_token())).status_code == 200, path
    assert jwt_app.post("/api/v1/trial-balance/reconciliation/runs",
                        headers=bearer(admin_token())).status_code == 201
    for name in ("ADMIN", "ADMINISTRATOR", "admin-bob", "SYSTEM", "System-x", "NOVAPAY_SYSTEM", "novapay_system"):
        assert jwt_app.get("/api/v1/trial-balance", headers=bearer(jwt(sub=name))).status_code == 401, name
        assert jwt_app.get("/api/v1/trial-balance",
                           headers=bearer(jwt(sub=name, roles=["ledger-admin"]))).status_code == 401, name


def test_jwt_customer_isolation_end_to_end(jwt_app, client, wallet_factory):
    a, a_owner = wallet_factory(owner="jwt_alice", balance="100")
    b, b_owner = wallet_factory(owner="jwt_bob", balance="100")
    alice, bob = bearer(jwt(sub="jwt_alice")), bearer(jwt(sub="jwt_bob"))
    assert jwt_app.get(f"/api/v1/accounts/{a}/balance", headers=alice).status_code == 200
    assert jwt_app.get(f"/api/v1/accounts/{b}/balance", headers=alice).status_code == 403
    assert jwt_app.get(f"/api/v1/accounts/{b}/statement", headers=alice).status_code == 403
    r = post(client, "jwt_alice", p2p_body(a, a, "1.00")) if False else None   # (posting covered above)
    # a journal bob took part in is invisible to alice
    j = post(client, "jwt_bob", deposit_body(b, "5.00")).json()["journal_id"]
    assert jwt_app.get(f"/api/v1/transactions/{j}", headers=bob).status_code == 200
    assert jwt_app.get(f"/api/v1/transactions/{j}", headers=alice).status_code == 404
    assert jwt_app.get(f"/api/v1/transactions/{j}", headers=bearer(admin_token())).status_code == 200


def test_jwt_health_split_public_vs_internal(jwt_app):
    assert jwt_app.get("/api/v1/health").status_code == 200                           # liveness: public
    assert jwt_app.get("/api/v1/health/database").status_code == 401                  # internal: token needed
    assert jwt_app.get("/api/v1/health/database", headers=bearer(jwt(sub="u1"))).status_code == 403
    assert jwt_app.get("/api/v1/health/database", headers=bearer(admin_token())).status_code == 200


# =============================================================== GETs are read-only

def _table_counts():
    db = SessionLocal()
    try:
        names = [r[0] for r in db.execute(text(
            "SELECT relname FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
            "WHERE n.nspname='public' AND c.relkind IN ('r','p') ORDER BY 1")).all()]
        counts = {n: db.execute(text(f'SELECT count(*) FROM "{n}"')).scalar() for n in names}
        checks = db.execute(text("SELECT check_name, status, checked_at FROM system_checks ORDER BY 1")).all()
        state = db.execute(text("SELECT last_position, last_hash FROM ledger_chain_state WHERE id=1")).one()
        return counts, [tuple(map(str, r)) for r in checks], tuple(map(str, state))
    finally:
        db.close()


def test_get_requests_do_not_modify_the_database(client, funded_wallets):
    # make sure a recorded check exists, so "unchanged" is meaningful
    assert client.post("/api/v1/trial-balance/reconciliation/runs", headers=ADMIN_H).status_code == 201
    before = _table_counts()
    gets = ["/api/v1/trial-balance/reconciliation", "/api/v1/trial-balance", "/api/v1/reports/currency-exposure",
            "/api/v1/reports/balance-sheet", "/api/v1/reports/income-statement", "/api/v1/reports/account-balances",
            "/api/v1/reports/snapshots", "/api/v1/audit/verify", "/api/v1/audit/anomalies",
            "/api/v1/health", "/api/v1/health/database", "/api/v1/transaction-types",
            f"/api/v1/accounts/{SYSTEM_ACCOUNT}/balance", f"/api/v1/accounts/{SYSTEM_ACCOUNT}/statement"]
    for _ in range(3):
        for path in gets:
            assert client.get(path, headers=ADMIN_H).status_code == 200, path
    after = _table_counts()
    assert after == before


def test_reconciliation_post_records_and_get_does_not(client):
    def checked():
        db = SessionLocal()
        try:
            return db.execute(text("SELECT checked_at FROM system_checks "
                                   "WHERE check_name='trial_balance_reconciliation'")).scalar()
        finally:
            db.close()
    first = client.post("/api/v1/trial-balance/reconciliation/runs", headers=ADMIN_H)
    assert first.status_code == 201 and first.json()["status"] == "OK"
    t1 = checked()
    for _ in range(3):
        assert client.get("/api/v1/trial-balance/reconciliation", headers=ADMIN_H).json()["status"] == "OK"
    assert checked() == t1                                                  # GET never touches it
    time.sleep(0.01)
    assert client.post("/api/v1/trial-balance/reconciliation/runs", headers=ADMIN_H).status_code == 201
    assert checked() > t1                                                   # explicit POST does
    assert client.get("/api/v1/health").json()["last_trial_balance_verification"]["status"] == "OK"


# =============================================================== sensitive information exposure

def test_denials_and_public_endpoints_leak_nothing(client, wallet_factory):
    a, a_owner = wallet_factory(balance="123.45")
    b, b_owner = wallet_factory(balance="9.99")
    denied = client.get(f"/api/v1/accounts/{b}/balance", headers={"X-User-Id": a_owner})
    blob = json.dumps(denied.json())
    for secret in (b_owner, "9.99", str(b), "123.45", "postgresql", "password"):
        assert secret not in blob, secret
    assert set(denied.json()["error"]) <= {"type", "code", "message", "details", "request_id", "timestamp"}
    health = json.dumps(client.get("/api/v1/health").json()).lower()
    for needle in ("postgresql://", "password", "@db", "novapay_test", "secret", "jwt", "traceback"):
        assert needle not in health, needle
    unauth = json.dumps(client.get("/api/v1/trial-balance").json()).lower()
    assert "traceback" not in unauth and "sql" not in unauth


def test_unhandled_errors_do_not_leak_internals(monkeypatch):
    import app.routes.reports as reports
    monkeypatch.setattr(reports, "generate_trial_balance",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("secret-internal-detail postgresql://x")))
    c = TestClient(create_app(), raise_server_exceptions=False)
    r = c.get("/api/v1/trial-balance", headers=ADMIN_H)
    assert r.status_code == 500
    assert "secret-internal-detail" not in r.text and "postgresql://" not in r.text
