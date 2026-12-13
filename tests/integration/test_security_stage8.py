"""Stage 8: authentication modes, production guards, CORS, docs exposure,
health endpoint and request-id traceability."""

import base64
import hashlib
import hmac
import json
import time

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from src import config
from src.middleware import auth
from src.database import SessionLocal, get_db
from src.main import create_app
from tests.integration.test_api_transactions import deposit_body, post

SECRET = "s" * 40


def b64(obj) -> str:
    raw = obj if isinstance(obj, bytes) else json.dumps(obj, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def jwt(claims=None, secret=SECRET, alg="HS256", header=None, **over):
    body = {"sub": "alice", "exp": int(time.time()) + 600, **(claims or {}), **over}
    head = header or {"alg": alg, "typ": "JWT"}
    signing = f"{b64(head)}.{b64(body)}"
    sig = hmac.new(secret.encode(), signing.encode(), hashlib.sha256).digest()
    return f"{signing}.{b64(sig)}"


@pytest.fixture
def jwt_client():
    return TestClient(create_app(auth_mode="jwt", jwt_secret=SECRET), raise_server_exceptions=False)


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


# ------------------------------------------------------------ JWT verification

def test_jwt_missing_or_malformed_token_rejected(jwt_client):
    for headers in ({}, {"Authorization": "Basic abc"}, {"Authorization": "Bearer"},
                    {"Authorization": "Bearer not.a.jwt"}, {"Authorization": "Bearer a.b"}):
        r = jwt_client.get("/api/v1/accounts/1/balance", headers=headers)
        assert r.status_code == 401, headers
        assert r.headers["www-authenticate"] == "Bearer"
        assert r.json()["error"]["type"] == "AUTHENTICATION_ERROR"
        assert r.headers["x-request-id"].startswith("req_")


@pytest.mark.parametrize("make", [
    lambda: jwt(secret="z" * 40),                                   # wrong key
    lambda: jwt(exp=int(time.time()) - 3600),                       # expired
    lambda: jwt(nbf=int(time.time()) + 3600),                       # not yet valid
    lambda: jwt(alg="HS512"),                                       # wrong alg
    lambda: jwt(header={"alg": "none", "typ": "JWT"}),              # alg=none
    lambda: jwt(sub=""), lambda: jwt(sub="a b"), lambda: jwt(sub=None),
    lambda: jwt(exp="never"),
])
def test_jwt_invalid_tokens_rejected(jwt_client, make):
    assert jwt_client.get("/api/v1/accounts/1/balance", headers=bearer(make())).status_code == 401


def test_jwt_tampered_payload_rejected(jwt_client):
    h, p, s = jwt().split(".")
    forged = b64({"sub": "alice", "roles": ["ledger-admin"], "exp": int(time.time()) + 600})
    assert jwt_client.get("/api/v1/audit/anomalies",
                          headers=bearer(f"{h}.{forged}.{s}")).status_code == 401


def test_jwt_client_supplied_x_user_id_is_ignored(jwt_client):
    r = jwt_client.get("/api/v1/audit/verify",
                       headers={**bearer(jwt(sub="bob")), "X-User-Id": "ADMIN:attacker"})
    assert r.status_code == 403                       # bob is a plain user


def test_jwt_admin_only_through_role_claim(jwt_client):
    assert jwt_client.get("/api/v1/audit/verify",
                          headers=bearer(jwt(roles=["ledger-admin"]))).status_code == 200
    assert jwt_client.get("/api/v1/audit/verify",
                          headers=bearer(jwt(roles=["viewer"]))).status_code == 403
    for sub in ("ADMIN:root", "admin", "SYSTEM", "system.bot"):          # no escalation by name
        assert jwt_client.get("/api/v1/audit/verify",
                              headers=bearer(jwt(sub=sub))).status_code == 401


def test_jwt_issuer_and_audience_enforced(monkeypatch):
    monkeypatch.setattr(config, "JWT_ISSUER", "idp.example")
    monkeypatch.setattr(config, "JWT_AUDIENCE", "novapay")
    c = TestClient(create_app(auth_mode="jwt", jwt_secret=SECRET), raise_server_exceptions=False)
    url = "/api/v1/accounts/1/balance"
    ok = jwt(iss="idp.example", aud="novapay")
    # authenticated (token accepted) but a non-admin may not read system account 1 -> 403, never 401
    assert c.get(url, headers=bearer(ok)).status_code == 403
    assert c.get(url, headers=bearer(jwt(iss="evil", aud="novapay"))).status_code == 401
    assert c.get(url, headers=bearer(jwt(iss="idp.example", aud="other"))).status_code == 401
    assert c.get(url, headers=bearer(jwt(iss="idp.example", aud=["x", "novapay"]))).status_code == 403


def test_jwt_end_to_end_owner_statement(jwt_client, wallet_factory):
    w, owner = wallet_factory(owner="carol", balance="25")
    ok = jwt_client.get(f"/api/v1/accounts/{w}/statement", headers=bearer(jwt(sub="carol")))
    assert ok.status_code == 200 and ok.json()["closing_balance"] == "25.0000"
    assert jwt_client.get(f"/api/v1/accounts/{w}/statement",
                          headers=bearer(jwt(sub="mallory"))).status_code == 403


def test_jwt_health_is_public_and_other_paths_are_not(jwt_client):
    assert jwt_client.get("/api/v1/health").status_code == 200
    assert jwt_client.get("/").status_code == 200
    assert jwt_client.get("/api/v1/trial-balance").status_code == 401


def test_verify_jwt_uses_constant_time_compare_and_pinned_alg():
    src = open(auth.__file__, encoding="utf-8").read()
    assert "hmac.compare_digest" in src and 'header.get("alg") != "HS256"' in src


# ---------------------------------------------------------- production guards

def test_production_refuses_untrusted_header_mode():
    with pytest.raises(RuntimeError, match="Refusing to start"):
        create_app(env="production", auth_mode="header", trust=False)


def test_production_allows_header_mode_only_with_explicit_gateway_trust():
    app = create_app(env="production", auth_mode="header", trust=True)
    assert app.docs_url is None and app.openapi_url is None            # docs off in prod


def test_production_with_jwt_ok_and_secret_strength_enforced():
    create_app(env="production", auth_mode="jwt", jwt_secret=SECRET)
    with pytest.raises(RuntimeError, match="at least 32"):
        create_app(env="production", auth_mode="jwt", jwt_secret="short")
    with pytest.raises(RuntimeError, match="jwt"):
        create_app(auth_mode="oauth-magic")


def test_wildcard_cors_forbidden_in_production():
    with pytest.raises(RuntimeError, match="Wildcard"):
        create_app(env="production", auth_mode="jwt", jwt_secret=SECRET, cors_origins=["*"])


def test_docs_exposure_is_configurable():
    dev = TestClient(create_app(env="development"))
    assert dev.get("/openapi.json").status_code == 200 and dev.get("/docs").status_code == 200
    prod = TestClient(create_app(env="production", auth_mode="jwt", jwt_secret=SECRET))
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert prod.get(path).status_code == 401                    # auth first
        assert prod.get(path, headers=bearer(jwt())).status_code == 404   # and not served
    forced = TestClient(create_app(env="production", auth_mode="jwt", jwt_secret=SECRET,
                                   enable_docs=True))
    assert forced.get("/openapi.json").status_code == 200


# ------------------------------------------------------------------------ CORS

def preflight(client, origin):
    return client.options("/api/v1/transactions", headers={
        "Origin": origin, "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "authorization,content-type"})


def test_cors_denied_by_default():
    c = TestClient(create_app())
    assert "access-control-allow-origin" not in preflight(c, "https://evil.example").headers


def test_cors_allow_list_only():
    c = TestClient(create_app(cors_origins=["https://app.example"]))
    ok = preflight(c, "https://app.example")
    assert ok.headers["access-control-allow-origin"] == "https://app.example"
    assert "access-control-allow-credentials" not in ok.headers
    assert "access-control-allow-origin" not in preflight(c, "https://evil.example").headers


# ------------------------------------------------------------------- health

def test_health_reports_database_partitions_and_last_verification(client):
    # Only POST .../runs records a verification (the GET is read-only), so the test creates its own precondition
    # instead of relying on another test file having run first.
    recorded = client.post("/api/v1/trial-balance/reconciliation/runs", headers={"X-User-Id": "ADMIN_health_check"})
    assert recorded.status_code == 201
    b = client.get("/api/v1/health").json()
    assert b["status"] == "ok" and b["database"]["status"] == "up"
    assert b["database"]["latency_ms"] >= 0
    assert b["partitions"]["status"] in ("OK", "WARN") and b["partitions"]["partitions"] >= 36
    assert b["last_trial_balance_verification"]["status"] == "OK"
    assert b["last_trial_balance_verification"]["checked_at"]
    assert b["schema_migrations_applied"] >= 16
    assert "password" not in json.dumps(b).lower() and "postgresql" not in json.dumps(b)


def test_health_returns_503_when_database_is_down():
    app = create_app()

    class Dead:
        def execute(self, *a, **k):
            raise RuntimeError("connection refused")

        def rollback(self):
            pass

        def close(self):
            pass

    app.dependency_overrides[get_db] = lambda: Dead()
    r = TestClient(app).get("/api/v1/health")
    assert r.status_code == 503 and r.json()["status"] == "unavailable"


def test_health_degraded_when_schema_incomplete(client, monkeypatch):
    from src.services import archive_service
    monkeypatch.setattr(archive_service, "partition_status",
                        lambda db: (_ for _ in ()).throw(RuntimeError("no table")))
    b = client.get("/api/v1/health").json()
    assert b["status"] == "degraded"


# ------------------------------------------------------- request traceability

def test_request_id_is_stored_on_the_journal(client, wallet_factory):
    w, u = wallet_factory()
    r = post(client, u, deposit_body(w, "10"))
    assert r.status_code == 201
    db = SessionLocal()
    try:
        rid = db.execute(text("SELECT request_id FROM journal_transactions WHERE journal_id = :j"),
                         {"j": r.json()["journal_id"]}).scalar_one()
    finally:
        db.close()
    assert rid == r.headers["X-Request-ID"]
