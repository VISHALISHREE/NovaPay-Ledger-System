"""Part C case study 1 q3: journal-entry standardisation (S1-S5), enforcement modes, regression audit."""
import pytest

from app import config
from app.database import SessionLocal
from app.errors import ApiError
from app.services import posting_standards as ps

W, SYS_LIAB, SYS_FEE, SYS_BAD = 1, 2, 3, 4
ROLES = {W: ("1001", False), SYS_LIAB: ("2001", True), SYS_FEE: ("4001", True), SYS_BAD: ("5010", True)}


def ln(acct, side, amt="10.0000", cur="INR", narr="x", ref="CUSTOMER_DEPOSIT", meta=None):
    return {"account_id": acct, "entry_type": side, "amount": amt, "currency": cur, "narrative": narr,
            "reference_type": ref, "metadata": meta or {}}


def good():
    return [ln(W, "DEBIT"), ln(SYS_LIAB, "CREDIT")]


def rules(lines, ttype="CUSTOMER_DEPOSIT"):
    return sorted({v["rule"] for v in ps.check_lines(ttype, lines, ROLES)})


def test_conforming_journal_passes():
    assert ps.check_lines("CUSTOMER_DEPOSIT", good(), ROLES) == []


def test_s1_single_line():
    assert "S1" in rules([ln(W, "DEBIT")])


@pytest.mark.parametrize("kw", [{"narr": ""}, {"narr": "   "}, {"ref": "OTHER"}, {"ref": None}])
def test_s2_narrative_and_reference(kw):
    lines = good()
    lines[0] = ln(W, "DEBIT", **kw)
    assert "S2" in rules(lines)


def test_s3_wallet_change_must_equal_liability_change():
    lines = [ln(W, "DEBIT", "10"), ln(SYS_LIAB, "CREDIT", "9")]
    assert "S3" in rules(lines)


def test_s3_is_per_currency():
    lines = [ln(W, "DEBIT", "10", "USD"), ln(SYS_LIAB, "CREDIT", "10", "INR")]
    assert "S3" in rules(lines)


def test_s4_unreviewed_component():
    lines = good()
    lines[0] = ln(W, "DEBIT", meta={"component": "CASHBAK"})
    assert rules(lines) == ["S4"]
    lines[0] = ln(W, "DEBIT", meta={"component": "CASHBACK"})
    assert rules(lines) == []


def test_s5_account_outside_catalogue_rejected_but_reversal_exempt():
    lines = [ln(W, "DEBIT"), ln(SYS_LIAB, "CREDIT", "10"), ln(SYS_BAD, "DEBIT"), ln(SYS_BAD, "CREDIT")]
    assert "S5" in rules(lines)
    rev = [dict(x, reference_type="REVERSAL") for x in lines]
    assert "S5" not in rules(rev, "REVERSAL")


def test_every_catalogue_type_is_a_registered_handler():
    from app.services.transactions import REGISTRY
    assert set(ps.CATALOGUE) == set(REGISTRY)


def _bad_lines(db):
    from sqlalchemy import text
    acct = db.execute(text("SELECT id FROM financial_accounts LIMIT 1")).scalar()
    return [ln(acct, "DEBIT", narr="")]


def test_enforce_mode_raises_and_off_warn_do_not(monkeypatch):
    db = SessionLocal()
    try:
        lines = _bad_lines(db)
        monkeypatch.setattr(config, "POSTING_STANDARDS_MODE", "enforce")
        with pytest.raises(ApiError) as e:
            ps.enforce(db, "CUSTOMER_DEPOSIT", lines)
        assert e.value.status == 500 and e.value.error_type == "POSTING_STANDARD_VIOLATION"
        for m in ("warn", "off"):
            monkeypatch.setattr(config, "POSTING_STANDARDS_MODE", m)
            ps.enforce(db, "CUSTOMER_DEPOSIT", lines)  # no raise
        monkeypatch.setattr(config, "POSTING_STANDARDS_MODE", "garbage")
        assert ps.mode() == "enforce"                    # unknown value fails closed
    finally:
        db.close()


def test_history_has_no_structural_violations():
    db = SessionLocal()
    try:
        r = ps.audit_journals(db)
        assert r["violations"] == 0, r["first"]
    finally:
        db.close()


def test_executor_rejects_nonconforming_journal_and_posts_nothing(client, wallet_factory, monkeypatch):
    """The gate is in the executor: a handler that builds a non-standard journal cannot post."""
    from app.services.transactions import REGISTRY
    h = REGISTRY["CUSTOMER_DEPOSIT"]
    orig = h.build

    def bad_build(*a, **k):
        built = orig(*a, **k)
        for e in built.entries:
            e["narrative"] = ""
        return built
    monkeypatch.setattr(h, "build", bad_build)
    monkeypatch.setattr(config, "POSTING_STANDARDS_MODE", "enforce")
    from tests.p1_support import ledger_entry_count
    from tests.integration.test_api_transactions import deposit_body, post
    wid, owner = wallet_factory(currency="INR", balance="0")
    before = ledger_entry_count()
    r = post(client, owner, deposit_body(wid, "10.00"))
    assert r.status_code == 500 and r.json()["error"]["type"] == "POSTING_STANDARD_VIOLATION", r.text
    assert ledger_entry_count() == before
