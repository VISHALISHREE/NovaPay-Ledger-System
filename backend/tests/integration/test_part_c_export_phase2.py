"""Phase 2 / Part C case studies 3 q4 and 5 q5: complete, tamper-evident regulatory export and its offline verification."""

import copy
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app import config
from app.database import SessionLocal
from app.errors import ApiError
from app.services import ledger_export
from tests.integration.test_api_transactions import deposit_body, post

READER = "ADMIN_test_reader"
KEY = "unit-test-signing-key-not-a-secret"
ROOT = next(p for p in Path(__file__).resolve().parents if (p / "scripts" / "ledger_export.py").is_file())


def today():
    return datetime.now(timezone.utc).date()


@pytest.fixture(scope="module")
def bundle():
    db = SessionLocal()
    try:
        return ledger_export.build_export(db, today(), today(), KEY, "test-key")
    finally:
        db.close()


@pytest.fixture
def fresh(bundle):
    return copy.deepcopy(bundle)


def test_export_is_complete_contiguous_and_verifies_offline(client, wallet_factory):
    w, u = wallet_factory(currency="INR", balance="0")
    assert post(client, u, deposit_body(w, "777.77")).status_code == 201
    db = SessionLocal()
    try:
        b = ledger_export.build_export(db, today(), today(), KEY, "test-key")
    finally:
        db.close()
    m = b["manifest"]
    assert m["format"] == ledger_export.FORMAT and m["entries"] == len(b["entries"]) >= 2
    positions = [e["chain_position"] for e in b["entries"]]
    assert positions == list(range(positions[0], positions[0] + len(positions)))           # contiguous span, no holes
    assert m["span"] == {"first_chain_position": positions[0], "last_chain_position": positions[-1]}
    assert m["server_verification"]["status"] == "VERIFIED"
    assert m["chain_head"]["position"] >= positions[-1]
    assert any(e["in_period"] and e["data"]["amount"] == "777.7700" for e in b["entries"])
    res = ledger_export.verify_export(b, KEY)
    assert res == {**res, "valid": True, "signature": "VALID", "errors": []}


def test_a_changed_amount_is_detected_at_the_exact_position(fresh):
    row = fresh["entries"][len(fresh["entries"]) // 2]
    row["data"]["amount"] = "0.0001" if row["data"]["amount"] != "0.0001" else "0.0002"
    res = ledger_export.verify_export(fresh, KEY)
    assert res["valid"] is False
    assert res["first_failure"] == {"chain_position": row["chain_position"], "type": "HASH_MISMATCH"}
    assert any(e["type"] == "DIGEST_MISMATCH" for e in res["errors"])


def test_a_backdated_effective_date_is_detected(fresh):
    row = fresh["entries"][5]
    row["data"]["effective_date"] = "2001-01-01T00:00:00+00:00"                           # the Wirecard backdating scenario
    res = ledger_export.verify_export(fresh, KEY)
    assert not res["valid"] and res["first_failure"]["chain_position"] == row["chain_position"]


def test_a_deleted_entry_breaks_the_link_at_the_next_position(fresh):
    removed = fresh["entries"].pop(10)
    nxt = fresh["entries"][10]
    res = ledger_export.verify_export(fresh, KEY)
    assert not res["valid"]
    assert {"chain_position": nxt["chain_position"], "type": "BROKEN_LINK"} in res["errors"]
    assert removed["chain_position"] != nxt["chain_position"]


def test_an_inserted_or_reordered_entry_is_detected(fresh):
    a, b = fresh["entries"][3], fresh["entries"][4]
    fresh["entries"][3], fresh["entries"][4] = b, a
    res = ledger_export.verify_export(fresh, KEY)
    assert not res["valid"]
    assert any(e["type"] == "POSITION_NOT_INCREASING" for e in res["errors"])


def test_a_forged_manifest_or_wrong_key_is_rejected_even_if_entries_are_untouched(fresh):
    fresh["manifest"]["chain_head"]["hash"] = "0" * 64
    res = ledger_export.verify_export(fresh, KEY)
    assert not res["valid"] and res["signature"] == "INVALID"
    assert ledger_export.verify_export(copy.deepcopy(fresh), "another-key")["signature"] == "INVALID"


def test_a_recomputed_digest_does_not_hide_tampering_from_the_hash_chain(fresh):
    """An attacker who edits an entry AND fixes the digest still fails the per-entry hash (and the signature)."""
    fresh["entries"][7]["data"]["narrative"] = "edited"
    fresh["manifest"]["entries_sha256"] = ledger_export._digest(fresh["entries"])
    res = ledger_export.verify_export(fresh)                                              # no key: chain check alone
    assert not res["valid"] and res["first_failure"]["type"] == "HASH_MISMATCH"


def test_unsigned_export_is_marked_unsigned_and_an_empty_period_is_valid():
    db = SessionLocal()
    try:
        empty = ledger_export.build_export(db, datetime(1999, 1, 1).date(), datetime(1999, 1, 31).date())
    finally:
        db.close()
    assert empty["entries"] == [] and empty["manifest"]["entries_in_period"] == 0
    res = ledger_export.verify_export(empty)
    assert res["valid"] is True and res["signature"] == "UNSIGNED"


def test_oversized_export_is_refused_with_a_clear_error(monkeypatch):
    monkeypatch.setattr(config, "EXPORT_MAX_ENTRIES", 5)
    db = SessionLocal()
    try:
        with pytest.raises(ApiError) as exc:
            ledger_export.build_export(db, today(), today())
    finally:
        db.close()
    assert exc.value.status == 422 and "Narrow the date range" in exc.value.message


def test_endpoint_is_admin_only_and_returns_the_bundle(client, monkeypatch):
    d = today().isoformat()
    assert client.get(f"/api/v1/audit/export?from_date={d}&to_date={d}", headers={"X-User-Id": "USER_x"}).status_code == 403
    assert client.get(f"/api/v1/audit/export?from_date={d}&to_date=2020-01-01", headers={"X-User-Id": READER}).status_code == 422
    monkeypatch.setattr(config, "EXPORT_SIGNING_KEY", KEY)
    r = client.get(f"/api/v1/audit/export?from_date=1999-01-01&to_date=1999-01-02", headers={"X-User-Id": READER})
    assert r.status_code == 200 and r.json()["manifest"]["signature"]["alg"] == "HMAC-SHA256"


def test_cli_exports_and_verifies_and_detects_tampering(tmp_path):
    env = dict(__import__("os").environ, NOVAPAY_EXPORT_SIGNING_KEY=KEY)
    out = tmp_path / "export.json"
    r = subprocess.run([sys.executable, str(ROOT / "scripts" / "ledger_export.py"), "export", "1999-01-01", "1999-01-31",
                        "--out", str(out)], capture_output=True, text=True, env=env)
    assert r.returncode == 0, r.stderr
    ok = subprocess.run([sys.executable, str(ROOT / "scripts" / "ledger_export.py"), "verify", str(out),
                         "--key-env", "NOVAPAY_EXPORT_SIGNING_KEY"], capture_output=True, text=True, env=env)
    assert ok.returncode == 0 and json.loads(ok.stdout)["signature"] == "VALID"
    doc = json.loads(out.read_text())
    doc["manifest"]["entries"] = 3
    out.write_text(json.dumps(doc))
    bad = subprocess.run([sys.executable, str(ROOT / "scripts" / "ledger_export.py"), "verify", str(out),
                          "--key-env", "NOVAPAY_EXPORT_SIGNING_KEY"], capture_output=True, text=True, env=env)
    assert bad.returncode == 1
