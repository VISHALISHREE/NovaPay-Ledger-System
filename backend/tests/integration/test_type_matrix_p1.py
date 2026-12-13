"""P1: three meaningful tests for each of the 20 specified transaction types.

For every type (PDF A4.2, numbers 1-20):
  * happy path       - exact, hand-derived balance effects, balanced entries, retrievable POSTED journal
  * validation       - a rejected request returns the expected 4xx, leaves the ledger entry count and the
                       watched wallet balances untouched
  * edge case        - a type-specific boundary or duplicate/limit rule (see tests/p1_support.py)

Tests only. Expected amounts are the ones the existing suite already asserts.
"""

import pytest

from app.services.transactions import REGISTRY
from tests.p1_support import BUILDERS, ledger_entry_count, make_env, post_body
from tests.integration.test_api_transactions import assert_balanced, balance

IDS = [b[1] for b in BUILDERS]


@pytest.fixture
def env(client, wallet_factory):
    return make_env(client, wallet_factory)


def test_registry_has_all_20_specified_types_numbered_1_to_20():
    by_number = {h.type_number: name for name, h in REGISTRY.items()}
    for number, name, *_ in BUILDERS:
        assert by_number.get(number) == name, (number, name, by_number.get(number))
    assert sorted(b[0] for b in BUILDERS) == list(range(1, 21))


@pytest.mark.parametrize("number,name,ok,bad,edge", BUILDERS, ids=IDS)
def test_type_happy_path_exact_and_balanced(env, number, name, ok, bad, edge):
    user, body, check = ok(env)
    assert body["transaction_type"] == name
    before = ledger_entry_count()
    r = post_body(env, user, body)
    assert r.status_code == 201, r.text
    posted = r.json()
    assert posted["status"] == "POSTED" and posted["transaction_type"] == name
    # A USD->INR conversion that sells previously bought foreign currency also books a SEPARATE FX_REALISED_PL journal (ADR-007);
    # on a database that already holds FX stock those 2 extra entries are legitimate, so count them out explicitly.
    from sqlalchemy import text
    from app.database import SessionLocal
    db = SessionLocal()
    try:
        realised = db.execute(text("SELECT count(*) FROM ledger_entries WHERE metadata->>'conversion_journal_id' = :j "
                                   "AND reference_type = 'FX_REALISED_PL'"), {"j": posted["journal_id"]}).scalar_one()
    finally:
        db.close()
    assert ledger_entry_count() - before - realised == len(posted["entries"]) >= 2
    assert_balanced(posted)                                  # per-currency debits == credits
    assert all(e["chain_position"] for e in posted["entries"])
    fetched = env.client.get(f"/api/v1/transactions/{posted['journal_id']}",
                             headers={"X-User-Id": "ADMIN_test_reader"})
    assert fetched.status_code == 200 and fetched.json() == posted
    check(posted)


@pytest.mark.parametrize("number,name,ok,bad,edge", BUILDERS, ids=IDS)
def test_type_validation_rejection_writes_nothing(env, number, name, ok, bad, edge):
    user, body, status, watch = bad(env)
    assert body["transaction_type"] == name
    before = ledger_entry_count()
    r = post_body(env, user, body)
    assert r.status_code == status, (r.status_code, r.text)
    err = r.json()["error"]
    assert err["type"] and err["code"] and err["request_id"]       # standard error format
    assert ledger_entry_count() == before                          # no partial posting
    for wallet, expected in watch.items():
        assert balance(env.client, wallet) == expected


@pytest.mark.parametrize("number,name,ok,bad,edge", BUILDERS, ids=IDS)
def test_type_edge_case(env, number, name, ok, bad, edge):
    edge(env)
