"""P1 Step 2 Stage 6: the REPORT-ONLY FX exposure / unrealised-FX job (`fx_revaluation_report`).

Isolation rules:
  * Report arithmetic is tested in a THROWAWAY SCHEMA (`scratch_p1_s6fx`) inside one transaction that is always rolled
    back. It holds copies of the real account catalog plus synthetic journals and rate snapshots, with no triggers,
    so no synthetic row can ever reach the real ledger or exchange_rate_snapshots.
  * Scheduler/job tests run against the real test database but only through the READ ONLY job, under a UNIQUE job
    name, and compare a fingerprint of the ledger, journals, rates and FX conversions before and after.
"""

import json
import re
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

import src.services.fx_revaluation_report as fxr
import src.services.scheduled_jobs as jobs
from src import config
from src.database import SessionLocal
from src.services import fx_service
from src.services import scheduler_service as svc
from src.services.scheduler_service import run_job

D0 = date(2034, 6, 15)
T0 = datetime(2034, 6, 15, 23, 31, tzinfo=timezone.utc)
SCRATCH = "scratch_p1_s6fx"
D = Decimal


def _name():
    return f"t8_{uuid.uuid4().hex[:12]}"


# ------------------------------------------------------------------ scratch ledger
TABLES = ("ledger_entries", "journal_transactions", "ledger_chain_state", "financial_accounts", "account_catalog",
          "exchange_rate_snapshots")


class Scratch:
    def __init__(self, db):
        self.db, self.now, self.n = db, datetime.now(timezone.utc), 0

    def sql(self, stmt, /, **p):
        return self.db.execute(text(stmt), p)

    def account(self, code, cur, owner="NOVAPAY_SYSTEM"):
        return self.sql("""
            SELECT a.id FROM financial_accounts a JOIN account_catalog c ON c.id = a.catalog_id
            WHERE c.account_code = :c AND a.currency = :cur AND a.owner_reference = :o ORDER BY a.id LIMIT 1""",
                        c=code, cur=cur, o=owner).scalar_one()

    def customer(self, cur, code="1001"):
        cat = self.sql("SELECT id FROM account_catalog WHERE account_code = :c", c=code).scalar_one()
        return self.sql("""INSERT INTO financial_accounts (account_number, catalog_id, owner_reference, currency)
                           VALUES (:n, :cat, :o, :cur) RETURNING id""",
                        n=(num := f"S6{uuid.uuid4().hex[:10]}"), o="cust-" + num, cat=cat, cur=cur).scalar_one()

    def post(self, *lines, status="POSTED"):
        """lines: (account_id, 'DEBIT'|'CREDIT', amount, currency)."""
        self.n += 1
        j = self.sql("""INSERT INTO journal_transactions (transaction_type, idempotency_key, created_by, status)
                        VALUES ('TEST', :k, 'scratch', :s) RETURNING journal_id""",
                     k=f"s6-{uuid.uuid4().hex}", s=status).scalar_one()
        for acct, side, amount, cur in lines:
            self.sql("""INSERT INTO ledger_entries (journal_id, account_id, entry_type, amount, currency, effective_date,
                                                    created_by, idempotency_key)
                        VALUES (:j, :a, :t, :amt, :cur, now(), 'scratch', :k)""",
                     j=j, a=acct, t=side, amt=D(amount), cur=cur, k=f"s6-{uuid.uuid4().hex}")
        return j

    def convert(self, cur, foreign, inr):
        """An INR -> `cur` conversion as the live handler books it on 1050: foreign position up, INR carrying down."""
        i, f = self.account("1050", config.BASE_CURRENCY), self.account("1050", cur)
        ci, cf = self.account("1001", config.BASE_CURRENCY), self.account("1001", cur)
        self.post((i, "CREDIT", inr, "INR"), (ci, "DEBIT", inr, "INR"))
        self.post((f, "DEBIT", foreign, cur), (cf, "CREDIT", foreign, cur))

    def rate(self, base, quote, rate, *, age_minutes=5, valid_from=None, valid_until=None, source="TEST"):
        rate = D(str(rate))
        self.sql("""INSERT INTO exchange_rate_snapshots (base_currency, quote_currency, rate, inverse_rate, source,
                                                         captured_at, valid_from, valid_until)
                    VALUES (:b, :q, :r, :i, :s, :c, :vf, :vu)""",
                 b=base, q=quote, r=rate, i=fx_service.q8(D(1) / rate), s=source,
                 c=self.now - timedelta(minutes=age_minutes),
                 vf=valid_from or self.now - timedelta(days=1), vu=valid_until)

    def report(self):
        return fxr.compute_fx_report(self.db, self.now, D0)

    def row(self, report, cur):
        return next(r for r in report["currencies"] if r["currency"] == cur)


def _make_scratch(db, *, accounts=True):
    db.execute(text(f"CREATE SCHEMA {SCRATCH}"))
    db.execute(text(f"SET LOCAL search_path TO {SCRATCH}, public"))
    for t in TABLES:
        db.execute(text(f"CREATE TABLE {SCRATCH}.{t} (LIKE public.{t} INCLUDING DEFAULTS INCLUDING IDENTITY)"))
    db.execute(text(f"INSERT INTO {SCRATCH}.ledger_chain_state (id, last_position, last_hash) VALUES (1, 0, NULL)"))
    if accounts:
        db.execute(text(f"INSERT INTO {SCRATCH}.account_catalog OVERRIDING SYSTEM VALUE SELECT * FROM public.account_catalog"))
        db.execute(text(f"INSERT INTO {SCRATCH}.financial_accounts OVERRIDING SYSTEM VALUE "
                        "SELECT * FROM public.financial_accounts WHERE owner_reference = 'NOVAPAY_SYSTEM'"))


@pytest.fixture
def s():
    db = SessionLocal()
    try:
        _make_scratch(db)
        sc = Scratch(db)
        have = {r[0].strip() for r in db.execute(text(
            "SELECT currency FROM financial_accounts WHERE owner_reference = 'NOVAPAY_SYSTEM'"))}
        assert {"INR", "USD", "EUR"} <= have, "the test database needs the INR/USD/EUR system accounts"
        yield sc
    finally:
        db.rollback()
        db.close()
    gone = SessionLocal()
    try:
        assert gone.execute(text("SELECT count(*) FROM pg_namespace WHERE nspname = :s"), {"s": SCRATCH}).scalar_one() == 0
    finally:
        gone.close()


@pytest.fixture
def bare():
    db = SessionLocal()
    try:
        _make_scratch(db, accounts=False)
        yield Scratch(db)
    finally:
        db.rollback()
        db.close()


# ------------------------------------------------------------------ 1. multiple currencies, gain
def test_multiple_currencies_exposure_rates_and_unrealised_gain(s):
    s.convert("USD", "100.0000", "8000.0000")             # cost 80.00 / USD
    s.convert("EUR", "50.0000", "4000.0000")              # cost 80.00 / EUR
    s.rate("USD", "INR", "83.5")
    s.rate("EUR", "INR", "90.25")
    r = s.report()
    usd, eur, inr = s.row(r, "USD"), s.row(r, "EUR"), s.row(r, "INR")
    assert usd["fx_position"] == "100.0000" and usd["fx_position_inr_value"] == "8350.0000"
    assert eur["fx_position"] == "50.0000" and eur["fx_position_inr_value"] == "4512.5000"
    assert usd["rate"]["status"] == eur["rate"]["status"] == "VALID" and inr["rate"]["status"] == "BASE"
    assert usd["rate"]["rate"] == "83.50000000" and eur["rate"]["snapshot_id"]
    u = r["unrealised"]
    assert u["valued_foreign_positions_inr"] == "12862.5000" and u["inr_carrying"] == "-12000.0000"
    assert (u["target_inr"], u["adjustment_inr"], u["direction"]) == ("862.5000", "862.5000", "GAIN")
    assert u["revaluation_required"] is True and u["complete"] is True and u["booked_4020_inr"] == "0.0000"
    assert r["complete"] is True and r["check_status"] == "OK" and r["unvalued"] == [] and r["errors"] == []
    assert r["mode"] == "REPORT_ONLY" and r["posting"] == "NONE" and "not posted" in r["summary"]
    assert {p["currency"] for p in u["positions"]} == {"USD", "EUR"} and u["attribution"] == "AGGREGATE_ONLY"


# ------------------------------------------------------------------ 2. positive and negative differences, zero
def test_negative_difference_is_a_loss(s):
    s.convert("USD", "100.0000", "8000.0000")
    s.rate("USD", "INR", "79")
    u = s.report()["unrealised"]
    assert (u["adjustment_inr"], u["direction"], u["revaluation_required"]) == ("-100.0000", "LOSS", True)


def test_zero_difference_needs_no_revaluation(s):
    s.convert("USD", "100.0000", "8000.0000")
    s.rate("USD", "INR", "80")
    u = s.report()["unrealised"]
    assert (u["adjustment_inr"], u["direction"], u["revaluation_required"]) == ("0.0000", "NONE", False)


def test_previously_booked_unrealised_result_is_netted(s):
    s.convert("USD", "100.0000", "8000.0000")
    s.rate("USD", "INR", "83.5")
    # a revaluation of +350 was already booked in the past: 1050-INR debit, 4020 credit
    i, p = s.account("1050", "INR"), s.account("4020", "INR")
    s.post((i, "DEBIT", "350.0000", "INR"), (p, "CREDIT", "350.0000", "INR"))
    u = s.report()["unrealised"]
    assert u["booked_4020_inr"] == "350.0000" and u["adjustment_inr"] == "0.0000" and u["direction"] == "NONE"


def test_only_posted_journals_are_counted(s):
    s.convert("USD", "100.0000", "8000.0000")
    f, c = s.account("1050", "USD"), s.account("1001", "USD")
    s.post((f, "DEBIT", "999.0000", "USD"), (c, "CREDIT", "999.0000", "USD"), status="DRAFT")
    s.rate("USD", "INR", "83.5")
    assert s.row(s.report(), "USD")["fx_position"] == "100.0000"


# ------------------------------------------------------------------ 3. zero exposure and empty ledger
def test_zero_exposure_reports_zero_and_is_complete(s):
    s.rate("USD", "INR", "83.5")
    r = s.report()
    assert r["complete"] is True and r["unvalued"] == []
    assert all(Decimal(x["fx_position"]) == 0 and Decimal(x["customer_balances"]) == 0 for x in r["currencies"])
    assert r["total_customer_exposure_inr"] == "0.0000"
    assert (r["unrealised"]["adjustment_inr"], r["unrealised"]["direction"]) == ("0.0000", "NONE")


def test_empty_ledger_without_any_rates_is_complete_but_lists_rate_gaps(s):
    r = s.report()
    assert r["complete"] is True and r["unvalued"] == [] and r["ledger"]["last_position"] == 0
    assert {i["currency"]: i["status"] for i in r["rate_issues"]} == {"USD": "MISSING", "EUR": "MISSING"}
    assert s.sql("SELECT count(*) FROM ledger_entries").scalar_one() == 0


def test_database_without_system_accounts_reports_errors_instead_of_crashing(bare):
    r = bare.report()
    assert r["complete"] is False and r["check_status"] == "WARNING"
    assert {e["code"] for e in r["errors"]} == {"MISSING_SYSTEM_ACCOUNT"} and len(r["errors"]) == 2
    assert r["unrealised"]["adjustment_inr"] is None and r["unrealised"]["complete"] is False


# ------------------------------------------------------------------ 4. missing and stale rates: never invented
def test_missing_rate_with_exposure_is_unvalued_and_no_adjustment_is_invented(s):
    s.convert("USD", "100.0000", "8000.0000")
    s.convert("EUR", "50.0000", "4000.0000")
    s.rate("EUR", "INR", "90.25")                                   # no USD rate at all
    r = s.report()
    assert [(u["currency"], u["reason"]) for u in r["unvalued"]] == [("USD", "MISSING")]
    usd = s.row(r, "USD")
    assert usd["rate"]["rate"] is None and usd["valued"] is False and usd["fx_position_inr_value"] is None
    u = r["unrealised"]
    assert u["complete"] is False and u["adjustment_inr"] is None and u["target_inr"] is None
    assert u["valued_foreign_positions_inr"] == "4512.5000"          # only what could be valued, labelled as such
    assert r["complete"] is False and r["check_status"] == "WARNING" and r["summary"].startswith("INCOMPLETE")


def test_stale_rate_is_reported_with_its_age_and_not_used(s):
    s.convert("USD", "100.0000", "8000.0000")
    s.rate("USD", "INR", "83.5", age_minutes=config.FX_MAX_RATE_AGE_MINUTES + 120)
    r = s.report()
    assert [(u["currency"], u["reason"]) for u in r["unvalued"]] == [("USD", "STALE")]
    assert {i["currency"]: i["status"] for i in r["rate_issues"]} == {"USD": "STALE", "EUR": "MISSING"}
    issue = next(i for i in r["rate_issues"] if i["currency"] == "USD")
    assert issue["age_seconds"] > issue["max_age_seconds"] == config.FX_MAX_RATE_AGE_MINUTES * 60
    assert s.row(r, "USD")["rate"]["applied_rate_if_valid"] == "83.50000000"        # shown for transparency only
    assert r["unrealised"]["adjustment_inr"] is None


def test_the_rate_age_boundary_matches_the_live_staleness_rule(s):
    s.convert("USD", "100.0000", "8000.0000")
    s.rate("USD", "INR", "83.5", age_minutes=config.FX_MAX_RATE_AGE_MINUTES)         # exactly at the limit: valid
    assert s.report()["unvalued"] == []
    s.sql("DELETE FROM exchange_rate_snapshots")
    s.rate("USD", "INR", "83.5", age_minutes=config.FX_MAX_RATE_AGE_MINUTES + 1)
    assert [u["reason"] for u in s.report()["unvalued"]] == ["STALE"]


def test_expired_rate_is_unvalued(s):
    s.convert("USD", "100.0000", "8000.0000")
    s.rate("USD", "INR", "83.5", valid_from=s.now - timedelta(days=2), valid_until=s.now - timedelta(minutes=1))
    assert [(u["currency"], u["reason"]) for u in s.report()["unvalued"]] == [("USD", "EXPIRED")]


def test_a_rate_that_is_not_yet_valid_is_treated_as_missing(s):
    s.convert("USD", "100.0000", "8000.0000")
    s.rate("USD", "INR", "83.5", valid_from=s.now + timedelta(hours=1))
    assert [(u["currency"], u["reason"]) for u in s.report()["unvalued"]] == [("USD", "MISSING")]


def test_stale_rate_without_exposure_is_listed_but_does_not_make_the_report_incomplete(s):
    s.convert("USD", "100.0000", "8000.0000")
    s.rate("USD", "INR", "83.5")
    s.rate("EUR", "INR", "90", age_minutes=24 * 60)
    r = s.report()
    assert r["complete"] is True and r["unvalued"] == []
    assert [(i["currency"], i["status"]) for i in r["rate_issues"]] == [("EUR", "STALE")]


def test_customer_balance_in_an_unvalued_currency_makes_exposure_incomplete(s):
    s.post((s.customer("USD"), "DEBIT", "10.0000", "USD"), (s.account("1001", "USD"), "CREDIT", "10.0000", "USD"))
    r = s.report()
    assert r["exposure_complete"] is False and [u["currency"] for u in r["unvalued"]] == ["USD"]
    assert r["total_customer_exposure_inr"] == "0.0000" and r["complete"] is False


def test_inverse_pair_uses_the_stored_inverse_rate(s):
    s.convert("USD", "100.0000", "8000.0000")
    s.rate("INR", "USD", "0.012")                                   # INR/USD stored; USD->INR is its inverse_rate
    usd = s.row(s.report(), "USD")
    assert usd["rate"]["direction"] == "INVERSE" and usd["rate"]["rate"] == str(fx_service.q8(D(1) / D("0.012")))
    assert usd["fx_position_inr_value"] == format((D(100) * fx_service.q8(D(1) / D("0.012"))).quantize(D("0.0001")), ".4f")


def test_latest_snapshot_supersedes_an_older_one(s):
    s.convert("USD", "100.0000", "8000.0000")
    s.rate("USD", "INR", "70", valid_from=s.now - timedelta(days=3), source="OLD")
    s.rate("USD", "INR", "83.5", valid_from=s.now - timedelta(hours=1), source="NEW")
    usd = s.row(s.report(), "USD")
    assert usd["rate"]["rate"] == "83.50000000" and usd["rate"]["source"] == "NEW"


# ------------------------------------------------------------------ 5. Decimal precision and rounding
@pytest.mark.parametrize("position, rate, expected", [
    ("1.0000", "83.12345", "83.1234"),       # exact tie, previous digit even: ROUND_HALF_EVEN keeps 4
    ("1.0000", "83.12355", "83.1236"),       # exact tie, previous digit odd: rounds up to 6
    ("100.0001", "83.12345678", "8312.3540"),
    ("0.0001", "83.5", "0.0084"),            # 0.00835: tie, previous digit 3 is odd, rounds up to 0.0084
    ("0.0003", "83.5", "0.0250"),            # 0.02505: tie, previous digit 0 is even, stays 0.0250
])
def test_inr_values_use_decimal_half_even_at_four_places(s, position, rate, expected):
    s.convert("USD", position, "1.0000")
    s.rate("USD", "INR", rate)
    exact = (D(position) * D(rate)).quantize(D("0.0001"), rounding="ROUND_HALF_EVEN")
    got = s.row(s.report(), "USD")["fx_position_inr_value"]
    assert got == format(exact, ".4f") == expected                   # independent Decimal computation AND fixed value


def test_report_contains_no_floats_and_is_json_serialisable(s):
    s.convert("USD", "123.4567", "9876.5432")
    s.rate("USD", "INR", "83.12345678")
    r = s.report()
    json.dumps(r)                                                    # raises if anything is not JSON-native

    def walk(x):
        if isinstance(x, float):
            raise AssertionError("float found in the report")
        if isinstance(x, dict):
            [walk(v) for v in x.values()]
        if isinstance(x, list):
            [walk(v) for v in x]
    walk(r)


# ------------------------------------------------------------------ 6. consistency with the live exposure report
def test_exposure_agrees_with_the_live_currency_exposure_function(s):
    for cur, bal in (("USD", "250.5000"), ("EUR", "75.2500")):
        s.post((s.customer(cur), "DEBIT", bal, cur), (s.account("1001", cur), "CREDIT", bal, cur))
    s.post((s.customer("INR"), "DEBIT", "1000.0000", "INR"), (s.account("1001", "INR"), "CREDIT", "1000.0000", "INR"))
    s.rate("USD", "INR", "83.5")
    s.rate("EUR", "INR", "90.25")
    live = fx_service.currency_exposure(s.db)
    r = s.report()
    assert r["total_customer_exposure_inr"] == live["total_customer_exposure_inr"]
    for lr in live["currencies"]:
        mine = s.row(r, lr["currency"])
        assert (mine["customer_balances"], mine["inr_equivalent"]) == (lr["customer_balances"], lr["inr_equivalent"])


def test_unrealised_figures_agree_with_the_posting_plan_when_every_rate_is_valid(s):
    s.convert("USD", "100.0000", "8000.0000")
    s.convert("EUR", "50.0000", "4000.0000")
    s.rate("USD", "INR", "83.5")
    s.rate("EUR", "INR", "90.25")
    plan = fx_service.unrealised_plan(s.db)                          # read-only on its own; the handler is not called
    u = s.report()["unrealised"]
    assert D(u["adjustment_inr"]) == plan["adjustment"].quantize(D("0.0001"))
    assert D(u["target_inr"]) == plan["target"]


def test_the_report_writes_nothing(s):
    s.convert("USD", "100.0000", "8000.0000")
    s.rate("USD", "INR", "83.5")
    counts = lambda: tuple(s.sql(f"SELECT (SELECT count(*) FROM ledger_entries), (SELECT count(*) FROM journal_transactions), "
                                 f"(SELECT count(*) FROM exchange_rate_snapshots), (SELECT last_position FROM ledger_chain_state)"
                                 ).one())
    before = counts()
    s.report()
    s.report()
    assert counts() == before


def test_the_report_module_contains_no_write_or_posting_code():
    """Static guard: every SQL string, import and call in the report module is read-only."""
    import ast
    tree = ast.parse(Path(fxr.__file__).read_text(encoding="utf-8"))
    doc = ast.get_docstring(tree, clean=False)
    strings = [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)
               and n.value != doc]
    sql = [x for x in strings if re.search(r"\b(SELECT|FROM)\b", x)]
    assert sql, "expected the module to contain its SQL"
    for stmt in strings:
        assert not re.search(r"\b(INSERT|UPDATE|DELETE|TRUNCATE|ALTER|DROP|CREATE|GRANT)\b", stmt, re.I), stmt
    imported = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    imported |= {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    assert not any(m and m.startswith("src.services.transactions") for m in imported), imported
    called = {n.func.attr for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)}
    assert not called & {"commit", "flush", "add", "add_all", "merge", "delete", "ingest_rate", "post", "execute_transaction"}


# ------------------------------------------------------------------ 7. scheduler integration on the real test database
def _fingerprint():
    db = SessionLocal()
    try:
        return tuple(db.execute(text("""
            SELECT (SELECT count(*) FROM ledger_entries), (SELECT max(chain_position) FROM ledger_entries),
                   (SELECT md5(string_agg(hash || ':' || chain_position::text, ',' ORDER BY chain_position))
                      FROM ledger_entries),
                   (SELECT count(*) FROM journal_transactions), (SELECT count(*) FROM exchange_rate_snapshots),
                   (SELECT count(*) FROM fx_conversions), (SELECT count(*) FROM balance_snapshots),
                   (SELECT last_position::text || last_hash FROM ledger_chain_state WHERE id = 1)
        """)).one())
    finally:
        db.close()


def _row(job, d=D0):
    db = SessionLocal()
    try:
        return db.execute(text("SELECT status, attempts, error, result, claimed_by, mode, next_retry_at FROM job_runs "
                               "WHERE job_name = :j AND run_date = :d"), {"j": job, "d": d}).one()
    finally:
        db.close()


def _check(job):
    db = SessionLocal()
    try:
        return db.execute(text("SELECT status, detail FROM system_checks WHERE check_name = :n"),
                          {"n": f"scheduler:{job}"}).first()
    finally:
        db.close()


def test_job_is_registered_report_only_disabled_by_default_and_schedule_is_configurable(monkeypatch):
    spec = svc.REGISTRY[jobs.FX_JOB]
    assert jobs.FX_JOB == "fx_revaluation_report" and spec.mode == svc.REPORT_ONLY
    assert svc.scheduled_time(spec) == (23, 30)
    assert jobs.FX_JOB not in config.SCHEDULER_ENABLED_JOBS and config.SCHEDULER_ENABLED_JOBS == ()
    assert svc.tick(now=T0) == []                                    # nothing enabled, nothing runs
    monkeypatch.setenv("NOVAPAY_SCHEDULE_FX_REVALUATION_REPORT_AT", "")
    assert svc.scheduled_time(spec) == (23, 30)                      # compose passes unset as empty
    monkeypatch.setenv("NOVAPAY_SCHEDULE_FX_REVALUATION_REPORT_AT", "04:45")
    assert svc.scheduled_time(spec) == (4, 45)


def test_compose_passes_the_fx_schedule_variable_and_does_not_enable_the_job():
    """The scheduler service runs exactly the four read-only jobs by default and never the ledger-posting job."""
    compose = next((p / "docker-compose.yml" for p in Path(__file__).resolve().parents
                    if (p / "docker-compose.yml").is_file()), None)
    if compose is None:
        pytest.skip("docker-compose.yml is not part of this build context")
    txt = compose.read_text(encoding="utf-8")
    block = txt[txt.index("  scheduler:"):]
    assert "NOVAPAY_SCHEDULE_FX_REVALUATION_REPORT_AT: ${NOVAPAY_SCHEDULE_FX_REVALUATION_REPORT_AT:-}" in block

    # The variable is passed through with an explicit default; read that default from the real file.
    m = re.search(r"NOVAPAY_SCHEDULER_JOBS: \$\{NOVAPAY_SCHEDULER_JOBS:-([^}]*)\}", block)
    assert m, "scheduler must pass NOVAPAY_SCHEDULER_JOBS with an explicit default"
    default_jobs = [j.strip() for j in m.group(1).split(",") if j.strip()]

    expected = {jobs.EOD_JOB, jobs.HASH_JOB, jobs.FX_JOB, jobs.FX_MONITOR_JOB}
    assert expected == {"eod_trial_balance", "hash_chain_verification", "fx_revaluation_report", "fx_holding_monitor"}
    assert len(default_jobs) == len(set(default_jobs)), "duplicate job in the default"
    assert set(default_jobs) == expected, f"unexpected scheduler default: {default_jobs}"   # fails if one is added or removed

    # Every default job exists and is read-only; the posting job is not among them.
    for name in default_jobs:
        assert name in svc.REGISTRY, name
        assert svc.REGISTRY[name].mode == svc.REPORT_ONLY, f"{name} would post to the ledger by default"
    assert jobs.FX_POST_JOB == "fx_revaluation_posting" and jobs.FX_POST_JOB not in default_jobs

    # The posting job stays available for explicit manual invocation (`scheduler.py once <job>` accepts any registered job).
    assert jobs.FX_POST_JOB in svc.REGISTRY and svc.REGISTRY[jobs.FX_POST_JOB].mode == svc.LIVE
    cli = next((p / "scripts" / "scheduler.py" for p in Path(__file__).resolve().parents
                if (p / "scripts" / "scheduler.py").is_file()), None)
    assert cli is not None and "svc.REGISTRY.get(args.job)" in cli.read_text(encoding="utf-8")


def test_real_run_succeeds_in_report_only_mode_and_leaves_the_ledger_unchanged():
    before = _fingerprint()
    name = _name()
    out = run_job(name, D0, jobs.fx_revaluation_report, now=T0, mode=svc.REPORT_ONLY)
    assert out.status == "SUCCEEDED", out.error
    row = _row(name)
    assert row.status == "SUCCEEDED" and row.mode == "REPORT_ONLY"
    res = row.result
    assert res["mode"] == "REPORT_ONLY" and res["posting"] == "NONE" and res["run_date"] == D0.isoformat()
    assert res["unrealised"]["basis"] == "REPORT_ONLY_NOT_POSTED"
    assert {c["currency"] for c in res["currencies"]} >= {"INR", "USD", "EUR"}
    assert _check(name).status == res["check_status"] and _check(name).status in ("OK", "WARNING")
    assert _fingerprint() == before                                  # ledger, hashes, journals, rates, conversions


def test_job_runs_in_a_repeatable_read_read_only_transaction(monkeypatch):
    seen = {}

    def spy(db, now, run_date):
        seen["ro"] = db.execute(text("SHOW transaction_read_only")).scalar_one()
        seen["iso"] = db.execute(text("SHOW transaction_isolation")).scalar_one()
        return {"summary": "spy", "complete": True, "check_status": "OK"}
    monkeypatch.setattr(jobs, "compute_fx_report", spy)
    assert run_job(_name(), D0, jobs.fx_revaluation_report, now=T0).status == "SUCCEEDED"
    assert seen == {"ro": "on", "iso": "repeatable read"}


def test_a_write_attempted_inside_the_job_is_rejected_and_nothing_persists(monkeypatch):
    before = _fingerprint()

    def sneaky(db, now, run_date):
        db.execute(text("INSERT INTO exchange_rate_snapshots (base_currency, quote_currency, rate, inverse_rate, source, "
                        "captured_at, valid_from) VALUES ('USD','INR',1,1,'SNEAKY', now(), now())"))
        return {"summary": "should never succeed"}
    monkeypatch.setattr(jobs, "compute_fx_report", sneaky)
    name = _name()
    out = run_job(name, D0, jobs.fx_revaluation_report, now=T0)
    assert out.status == "FAILED" and out.reason == "terminal_operator_required"        # a bug is terminal, not retried
    assert "read-only" in out.error.lower() and _row(name).next_retry_at is None
    assert _fingerprint() == before


def test_duplicate_execution_for_the_same_date_is_skipped():
    name, calls = _name(), []

    def counted(db, claim):
        calls.append(1)
        return jobs.fx_revaluation_report(db, claim)
    assert run_job(name, D0, counted, now=T0).status == "SUCCEEDED"
    assert run_job(name, D0, counted, now=T0 + timedelta(hours=1)).status == "SKIPPED"
    assert len(calls) == 1


def test_concurrent_workers_produce_exactly_one_report():
    name, calls, barrier = _name(), [], threading.Barrier(6)

    def counted(db, claim):
        calls.append(1)
        return jobs.fx_revaluation_report(db, claim)

    def worker(i):
        barrier.wait()
        return run_job(name, D0, counted, now=T0, worker=f"w{i}")
    with ThreadPoolExecutor(6) as ex:
        outs = list(ex.map(worker, range(6)))
    assert len(calls) == 1 and sorted(o.status for o in outs) == ["SKIPPED"] * 5 + ["SUCCEEDED"]


def test_overlapping_runs_for_different_dates_are_prevented_by_the_advisory_lock():
    holder = SessionLocal()
    try:
        holder.execute(text("SELECT pg_advisory_lock(hashtext(:k))"), {"k": f"novapay:job:{jobs.FX_JOB}"})
        name = _name()
        busy = run_job(name, D0, jobs.fx_revaluation_report, now=T0)
        assert busy.status == "FAILED" and "already running" in busy.error and busy.reason is None   # transient
        assert _row(name).next_retry_at is not None
    finally:
        holder.execute(text("SELECT pg_advisory_unlock_all()"))
        holder.close()
    ok = run_job(name, D0, jobs.fx_revaluation_report, now=T0 + timedelta(seconds=svc.backoff_seconds(1) + 1))
    assert ok.status == "SUCCEEDED" and ok.attempts == 2


# ------------------------------------------------------------------ 8. failure recording and retry classification
def test_a_database_failure_is_transient_and_retried_with_backoff(monkeypatch):
    state = {"n": 0}

    def flaky(db, now, run_date):
        state["n"] += 1
        if state["n"] == 1:
            raise OperationalError("SELECT 1", {}, Exception("server closed the connection unexpectedly"))
        return {"summary": "ok", "complete": True, "check_status": "OK"}
    monkeypatch.setattr(jobs, "compute_fx_report", flaky)
    name = _name()
    out = run_job(name, D0, jobs.fx_revaluation_report, now=T0)
    assert out.status == "FAILED" and out.reason is None and "OperationalError" in out.error
    assert _row(name).next_retry_at == T0 + timedelta(seconds=svc.backoff_seconds(1))
    assert _check(name).status == "FAILED"
    assert run_job(name, D0, jobs.fx_revaluation_report,
                   now=T0 + timedelta(seconds=svc.backoff_seconds(1) + 1)).status == "SUCCEEDED"


@pytest.mark.parametrize("exc", [ValueError("bad"), TypeError("bad"), KeyError("k"), ZeroDivisionError()])
def test_unexpected_report_errors_are_terminal_and_need_an_operator(monkeypatch, exc):
    def broken(db, now, run_date):
        raise exc
    monkeypatch.setattr(jobs, "compute_fx_report", broken)
    name = _name()
    out = run_job(name, D0, jobs.fx_revaluation_report, now=T0)
    assert out.status == "FAILED" and out.reason == "terminal_operator_required"
    row = _row(name)
    assert row.next_retry_at is None and type(exc).__name__ in row.error
    assert run_job(name, D0, jobs.fx_revaluation_report, now=T0 + timedelta(days=1)).status == "SKIPPED"
    assert svc.is_terminal(exc)


def test_a_failed_report_can_be_rerun_by_an_audited_operator_retry(monkeypatch):
    calls = {"n": 0}

    def once_broken(db, now, run_date):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ValueError("report bug")
        return {"summary": "fixed", "complete": True, "check_status": "OK"}
    monkeypatch.setattr(jobs, "compute_fx_report", once_broken)
    name = _name()
    assert run_job(name, D0, jobs.fx_revaluation_report, now=T0).status == "FAILED"
    ok = run_job(name, D0, jobs.fx_revaluation_report, now=T0 + timedelta(minutes=5), operator="rhea",
                 reason_text="patched report")
    assert ok.status == "SUCCEEDED" and ok.attempts == 2
    db = SessionLocal()
    try:
        [ev] = svc.operator_events(db, name)
    finally:
        db.close()
    assert (ev["operator"], ev["reason"], ev["attempt"]) == ("rhea", "patched report", 2)
    assert "ValueError: report bug" in ev["previous_error"]


def test_an_incomplete_valuation_succeeds_with_a_warning_and_is_not_retried(monkeypatch, caplog):
    incomplete = {"complete": False, "check_status": "WARNING", "summary": "INCOMPLETE unvalued=USD errors=0",
                  "unvalued": [{"currency": "USD", "reason": "STALE"}], "rate_issues": [{"currency": "USD"}],
                  "errors": []}
    monkeypatch.setattr(jobs, "compute_fx_report", lambda db, now, run_date: dict(incomplete))
    name = _name()
    import logging
    with caplog.at_level(logging.INFO, logger="novapay.scheduler"):
        out = run_job(name, D0, jobs.fx_revaluation_report, now=T0)
    assert out.status == "SUCCEEDED"                                  # data gap, not a job failure: a retry cannot fix it
    assert _row(name).next_retry_at is None
    chk = _check(name)
    assert chk.status == "WARNING" and chk.detail.startswith("INCOMPLETE")
    ev = [json.loads(r.getMessage()) for r in caplog.records if '"fx_report_incomplete"' in r.getMessage()]
    assert ev and ev[0]["unvalued"] == ["USD"]


def test_scheduler_check_status_defaults_to_ok_for_the_other_jobs(monkeypatch):
    name = _name()
    assert run_job(name, D0, lambda db, c: {"summary": "plain"}, now=T0).status == "SUCCEEDED"
    assert _check(name).status == "OK"
