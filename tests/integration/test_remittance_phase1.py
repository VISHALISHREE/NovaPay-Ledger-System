"""Phase 1 / Part B scenario 2 (spec B6): multi-currency P2P with regulatory limits (KYC tier, LRS quota, FX rate snapshot,
markup, transfer fee, TCS, compound journal, LRS utilisation counter, FEMA remittance receipt)."""

import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from src import config
from src.database import SessionLocal
from src.errors import ApiError
from src.services import fx_service
from src.services.lrs_service import financial_year, tcs_for
from src.services.transaction_executor import process_transaction
from tests.conftest import new_key
from tests.integration.test_api_transactions import assert_balanced, balance, deposit_body, post
from tests.integration.test_fx import put_rate
from tests.integration.test_transaction_types import ADMIN, err_type, tx

D = Decimal


def profile(client, owner, tier=2, verified=True, country="IN"):
    r = client.put(f"/api/v1/customers/{owner}/profile", headers={"X-User-Id": ADMIN},
                   json={"kyc_verified": verified, "kyc_tier": tier, "residency_country": country})
    assert r.status_code == 200, r.text
    return r.json()


@pytest.fixture
def rahul_sarah(client, wallet_factory):
    assert put_rate(client, "USD", "INR", "83.00").status_code == 201
    inr, rahul = wallet_factory()
    usd, sarah = wallet_factory(currency="USD")
    assert post(client, ADMIN, deposit_body(inr, "100000.00")).status_code == 201
    profile(client, rahul, tier=2)
    return inr, rahul, usd, sarah


def remit(client, owner, inr, usd, amount="250", key=None, **over):
    payload = {"sender_account_id": inr, "recipient_account_id": usd, "amount": amount, "currency": "USD",
               "purpose_code": "S0305", "recipient_country": "US", "declaration_accepted": True, **over}
    return tx(client, owner, "P2P_TRANSFER_INTERNATIONAL", payload, key=key)


def lrs(client, owner, who=ADMIN):
    return client.get(f"/api/v1/customers/{owner}/lrs", headers={"X-User-Id": who}).json()


def test_tcs_arithmetic():
    assert tcs_for(D("0"), D("20750")) == D("0.0000")                       # below INR 7 lakh
    assert tcs_for(D("695000"), D("20750")) == D("787.5000")                # only the part above 7 lakh: 15,750 x 5%
    assert tcs_for(D("800000"), D("20750")) == D("1037.5000")               # all of it is above the threshold
    assert financial_year(datetime(2026, 3, 31).date()) == "2025-26" and financial_year(datetime(2026, 4, 1).date()) == "2026-27"


def test_scenario_2_usd_250_rahul_to_sarah_end_to_end(client, rahul_sarah):
    inr, rahul, usd, sarah = rahul_sarah
    r = remit(client, rahul, inr, usd, "250")
    assert r.status_code == 201, r.text
    body = r.json()
    assert_balanced(body)                                                    # INR and USD each balance on their own
    inr_equiv = D("250") * D("83.00")
    markup = (inr_equiv * config.FX_MARKUP_RATE).quantize(D("0.0001"))
    total = inr_equiv + markup + D("50")
    assert (markup, total) == (D("103.7500"), D("20903.7500"))
    assert balance(client, inr) == D("100000.00") - total                    # USD 250 x 83 + 0.5% markup + INR 50 fee
    assert balance(client, usd) == D("250.0000")                             # Sarah receives exactly USD 250
    lines = {(e["narrative"], e["entry_type"], e["currency"]): D(e["amount"]) for e in body["entries"]}
    assert lines[("International transfer: principal debited", "CREDIT", "INR")] == inr_equiv
    assert lines[("FX holding (INR)", "CREDIT", "INR")] == inr_equiv
    assert lines[("FX holding (foreign currency)", "DEBIT", "USD")] == D("250")
    assert lines[("International transfer received", "DEBIT", "USD")] == D("250")
    assert lines[("International transfer: fx_markup", "CREDIT", "INR")] == markup           # FX revenue
    assert lines[("International transfer: transfer_fee", "CREDIT", "INR")] == D("50")      # transfer fee revenue
    assert not any("tcs" in e["narrative"] for e in body["entries"])                         # below the INR 7 lakh threshold
    assert "receipt FEMA-" in body["description"]

    counter = lrs(client, rahul)                                                             # LRS utilisation counter (metadata)
    assert counter["used"]["month_usd"] == "250.0000" and counter["used"]["financial_year_usd"] == "250.0000"
    assert counter["remaining"] == {"month_usd": "250.0000", "financial_year_usd": "2250.0000"}
    assert counter["financial_year"] == financial_year(datetime.now(timezone.utc).date())

    rec = client.get(f"/api/v1/remittances/{body['journal_id']}/receipt", headers={"X-User-Id": rahul}).json()
    doc = rec["document"]
    assert rec["receipt_number"] == doc["receipt_number"] and doc["receipt_number"].startswith("FEMA-")
    assert doc["remittance"]["amount"] == "250.0000" and doc["remittance"]["currency"] == "USD" and doc["remittance"]["scheme"] == "LRS"
    assert "Foreign Exchange Management Act" in doc["remittance"]["legal_basis"] and doc["remittance"]["declaration"]
    assert doc["conversion"]["rate_inr_per_unit"] == "83.00000000" and doc["conversion"]["total_debited_inr"] == "20903.7500"
    assert doc["conversion"]["transfer_fee_inr"] == "50.0000" and doc["conversion"]["tcs_inr"] == "0.0000"
    assert doc["lrs"]["utilised_before_usd"] == "0.0000" and doc["lrs"]["utilised_after_usd"] == "250.0000"
    assert doc["remitter"]["kyc_tier"] == 2 and doc["beneficiary"]["country"] == "US"
    assert hashlib.sha256(json.dumps(doc, sort_keys=True, default=str).encode()).hexdigest() == rec["sha256"]   # tamper-evident
    assert client.get(f"/api/v1/remittances/{body['journal_id']}/receipt", headers={"X-User-Id": sarah}).status_code == 200   # beneficiary
    assert client.get(f"/api/v1/remittances/{body['journal_id']}/receipt", headers={"X-User-Id": "USER_stranger"}).status_code == 404

    db = SessionLocal()
    try:
        with pytest.raises(DBAPIError):
            db.execute(text("UPDATE remittance_receipts SET owner_reference = 'x' WHERE journal_id = :j"), {"j": body["journal_id"]})
        db.rollback()
        with pytest.raises(DBAPIError):
            db.execute(text("DELETE FROM lrs_transfers WHERE journal_id = :j"), {"j": body["journal_id"]})
        db.rollback()
    finally:
        db.close()


def test_idempotent_replay_does_not_double_count_the_lrs_quota(client, rahul_sarah):
    inr, rahul, usd, sarah = rahul_sarah
    key = new_key()
    a = remit(client, rahul, inr, usd, key=key)
    b = remit(client, rahul, inr, usd, key=key)
    assert a.status_code == 201 and b.status_code == 200 and a.json()["journal_id"] == b.json()["journal_id"]
    assert lrs(client, rahul)["used"]["transfers"] == 1 and balance(client, usd) == D("250.0000")


def test_tier_2_monthly_limit_usd_500_is_enforced_and_failed_attempts_change_nothing(client, rahul_sarah):
    inr, rahul, usd, sarah = rahul_sarah
    assert remit(client, rahul, inr, usd, "250").status_code == 201
    assert remit(client, rahul, inr, usd, "250").status_code == 201                          # exactly USD 500
    before = balance(client, inr)
    r = remit(client, rahul, inr, usd, "1")
    assert r.status_code == 422 and err_type(r) == "LRS_MONTHLY_LIMIT_EXCEEDED"
    d = r.json()["error"]["details"]
    assert d["limit_usd"] == "500" and d["used_this_month_usd"] == "500.0000" and d["remaining_usd"] == "0.0000"
    assert balance(client, inr) == before and lrs(client, rahul)["used"]["transfers"] == 2


def test_annual_limit_and_national_cap(client, rahul_sarah, monkeypatch):
    inr, rahul, usd, sarah = rahul_sarah
    monkeypatch.setitem(config.LRS_TIER_LIMITS_USD, 2, (D("10000"), D("600")))                # tier-2 annual USD 600
    assert remit(client, rahul, inr, usd, "400").status_code == 201
    r = remit(client, rahul, inr, usd, "250")
    assert err_type(r) == "LRS_ANNUAL_LIMIT_EXCEEDED"
    assert r.json()["error"]["details"]["remaining_usd"] == "200.0000"
    monkeypatch.setitem(config.LRS_TIER_LIMITS_USD, 2, (D("10000"), D("10000000")))
    monkeypatch.setattr(config, "LRS_ANNUAL_CAP_USD", D("500"))                               # the national cap still applies
    assert err_type(remit(client, rahul, inr, usd, "250")) == "LRS_ANNUAL_LIMIT_EXCEEDED"
    assert remit(client, rahul, inr, usd, "100").status_code == 201


def test_kyc_requirements(client, wallet_factory, rahul_sarah):
    inr, rahul, usd, sarah = rahul_sarah
    inr2, owner2 = wallet_factory(balance="50000")
    usd2, _ = wallet_factory(owner="USER_recipient_x", currency="USD")
    assert err_type(remit(client, owner2, inr2, usd2)) == "KYC_REQUIRED"                      # no profile
    profile(client, owner2, tier=1)
    assert err_type(remit(client, owner2, inr2, usd2)) == "KYC_TIER_INSUFFICIENT"            # tier 1: no international transfers
    profile(client, owner2, tier=2, verified=False)
    assert err_type(remit(client, owner2, inr2, usd2)) == "KYC_REQUIRED"                     # tier 2 but KYC not verified
    profile(client, owner2, tier=2)
    assert remit(client, owner2, inr2, usd2).status_code == 201
    assert client.put(f"/api/v1/customers/{owner2}/profile", headers={"X-User-Id": owner2}, json={"kyc_tier": 3}).status_code == 403
    assert client.get(f"/api/v1/customers/{owner2}/lrs", headers={"X-User-Id": rahul}).status_code == 403
    assert client.put(f"/api/v1/customers/{owner2}/profile", headers={"X-User-Id": ADMIN}, json={"kyc_tier": 9}).status_code == 400


def test_validation_rules(client, rahul_sarah):
    inr, rahul, usd, sarah = rahul_sarah
    assert err_type(remit(client, rahul, inr, usd, declaration_accepted=False)) == "COMPLIANCE_REJECTED"
    assert err_type(remit(client, rahul, inr, usd, recipient_country="IN")) == "VALIDATION_ERROR"
    assert err_type(remit(client, rahul, inr, inr)) == "VALIDATION_ERROR"                    # same wallet
    assert remit(client, rahul, inr, usd, amount=250.5).status_code == 422                  # floats are never money
    assert remit(client, rahul, inr, usd, purpose_code="bad code").status_code == 422
    assert err_type(remit(client, "USER_stranger", inr, usd)) in ("AUTHORISATION_ERROR", "FORBIDDEN")


def test_insufficient_inr_balance_posts_nothing_and_leaves_the_counter_untouched(client, wallet_factory):
    assert put_rate(client, "USD", "INR", "83.00").status_code == 201
    inr, owner = wallet_factory(balance="1000")
    usd, _ = wallet_factory(currency="USD")
    profile(client, owner, tier=2)
    r = remit(client, owner, inr, usd, "250")
    assert r.status_code == 422 and err_type(r) == "INSUFFICIENT_BALANCE"
    assert balance(client, inr) == D("1000.0000") and balance(client, usd) == D("0.0000") and lrs(client, owner)["used"]["transfers"] == 0


def test_tcs_five_percent_above_inr_7_lakh_in_the_financial_year(client, rahul_sarah, wallet_factory):
    inr, rahul, usd, sarah = rahul_sarah
    # earlier remittances in the same financial year total INR 6,95,000 (bookkeeping counter rows referencing real journals)
    prior = post(client, ADMIN, deposit_body(inr, "10.00")).json()["journal_id"]
    db = SessionLocal()
    try:
        fy = financial_year(datetime.now(timezone.utc).date())
        db.execute(text("""INSERT INTO lrs_transfers (owner_reference, journal_id, financial_year, month_key, currency, foreign_amount,
                           usd_equivalent, inr_amount, tcs_amount, purpose_code) VALUES (:o, :j, :fy, '2000-01', 'USD', 100, 100, 695000, 0, 'S0305')"""),
                   {"o": rahul, "j": prior, "fy": fy})
        db.commit()
    finally:
        db.close()
    r = remit(client, rahul, inr, usd, "250")
    assert r.status_code == 201, r.text
    assert_balanced(r.json())
    tcs = D("787.5000")                                                                      # 5% of the INR 15,750 above INR 7 lakh
    amounts = {e["narrative"]: D(e["amount"]) for e in r.json()["entries"] if e["entry_type"] == "CREDIT" and e["currency"] == "INR"}
    assert amounts["International transfer: tcs"] == tcs
    assert balance(client, inr) == D("100010.00") - (D("20750") + D("103.75") + D("50") + tcs)
    doc = client.get(f"/api/v1/remittances/{r.json()['journal_id']}/receipt", headers={"X-User-Id": rahul}).json()["document"]
    assert doc["conversion"]["tcs_inr"] == "787.5000" and doc["lrs"]["tcs_rate"] == "0.05"
    assert lrs(client, rahul)["used"]["tcs_paid_inr"] == "787.5000"


def test_reversal_frees_the_quota_and_mirrors_both_currencies(client, rahul_sarah):
    inr, rahul, usd, sarah = rahul_sarah
    r = remit(client, rahul, inr, usd, "300")
    assert lrs(client, rahul)["used"]["month_usd"] == "300.0000"
    rev = client.post(f"/api/v1/transactions/{r.json()['journal_id']}/reversal", json={"reason": "remitter request"},
                      headers={"X-User-Id": ADMIN, "X-Idempotency-Key": new_key()})
    assert rev.status_code == 201, rev.text
    assert balance(client, usd) == D("0.0000") and balance(client, inr) == D("100000.0000")
    assert lrs(client, rahul)["used"]["month_usd"] == "0.0000" and lrs(client, rahul)["used"]["transfers"] == 0
    assert remit(client, rahul, inr, usd, "500").status_code == 201                          # the full tier-2 month is available again


def test_stale_rate_rejected_and_cached_rate_fallback_applies_warning_and_wider_spread(client, rahul_sarah):
    inr, rahul, usd, sarah = rahul_sarah
    old = (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat()
    snap = client.post("/api/v1/fx/rates", json={"base_currency": "USD", "quote_currency": "INR", "rate": "82.00", "source": "TEST",
                                                "captured_at": old, "valid_from": old}, headers={"X-User-Id": ADMIN}).json()
    assert err_type(remit(client, rahul, inr, usd, "100", rate_snapshot_id=snap["snapshot_id"])) == "STALE_RATE"
    fx_service.set_rate_provider(lambda: (_ for _ in ()).throw(RuntimeError("provider down")))
    try:
        r = remit(client, rahul, inr, usd, "100", rate_snapshot_id=snap["snapshot_id"])
        assert r.status_code == 201 and r.json()["warnings"]
        spread = config.FX_MARKUP_RATE + config.FX_FALLBACK_EXTRA_SPREAD
        expected = D("8200.0000") + (D("8200.0000") * spread).quantize(D("0.0001")) + D("50")
        assert D("100000.00") - balance(client, inr) == expected
    finally:
        fx_service.set_rate_provider(None)
        fx_service.fx_provider_breaker = type(fx_service.fx_provider_breaker)("fx-rate-provider")


def test_two_concurrent_remittances_cannot_both_use_the_same_remaining_quota(client, rahul_sarah):
    inr, rahul, usd, sarah = rahul_sarah
    body = lambda: {"transaction_type": "P2P_TRANSFER_INTERNATIONAL", "payload": {        # noqa: E731
        "sender_account_id": inr, "recipient_account_id": usd, "amount": "300", "currency": "USD", "purpose_code": "S0305",
        "recipient_country": "US", "declaration_accepted": True}}

    def go(i):
        try:
            return process_transaction(rahul, f"conc-{new_key()}", body()).status_code
        except ApiError as exc:
            return exc.error_type

    with ThreadPoolExecutor(4) as ex:
        results = list(ex.map(go, range(4)))
    assert results.count(201) == 1 and results.count("LRS_MONTHLY_LIMIT_EXCEEDED") == 3, results     # tier-2 month = USD 500
    assert lrs(client, rahul)["used"]["month_usd"] == "300.0000" and balance(client, usd) == D("300.0000")
