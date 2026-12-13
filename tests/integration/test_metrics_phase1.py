"""Phase 1 / Part A10.3: operational metrics (latency percentiles, success/failure by type, trial balance + hash chain status)."""

from src import metrics
from tests.integration.test_api_transactions import deposit_body, post, withdraw_body
from tests.integration.test_transaction_types import ADMIN


def test_percentiles_and_rates_are_computed_from_recorded_samples():
    metrics.reset()
    for ms in range(1, 101):
        metrics.record("CUSTOMER_DEPOSIT", "POSTED", float(ms))
    metrics.record("CUSTOMER_DEPOSIT", "FAILED", 5.0)
    s = metrics.snapshot()["by_type"]["CUSTOMER_DEPOSIT"]
    assert s["latency_ms"]["p50"] == 50.0 and s["latency_ms"]["p95"] == 95.0 and s["latency_ms"]["p99"] == 99.0
    assert s["counts"] == {"POSTED": 100, "FAILED": 1} and s["success_rate"] == round(100 / 101, 4)
    assert metrics.percentile([], 0.5) is None
    metrics.reset()


def test_metrics_endpoint_reports_real_traffic_and_requires_admin(client, wallet_factory):
    metrics.reset()
    wallet, owner = wallet_factory()
    assert post(client, ADMIN, deposit_body(wallet, "100.00")).status_code == 201
    assert post(client, owner, withdraw_body(wallet, "999999.00")).status_code == 422          # insufficient balance -> FAILED
    r = client.get("/api/v1/admin/metrics", headers={"X-User-Id": ADMIN})
    assert r.status_code == 200
    m = r.json()
    assert m["by_type"]["CUSTOMER_DEPOSIT"]["counts"]["POSTED"] == 1
    assert m["by_type"]["CUSTOMER_WITHDRAWAL"]["success_rate"] == 0.0
    assert m["transactions"]["latency_ms"]["p99"] is not None and set(m["breakers"]) == {"payment-gateway", "bank-transfer-api", "fx-rate-provider"}
    assert "discrepancy_count" in m["trial_balance"] and "hash_chain" in m
    assert client.get("/api/v1/admin/metrics", headers={"X-User-Id": "USER_x"}).status_code == 403
    metrics.reset()
