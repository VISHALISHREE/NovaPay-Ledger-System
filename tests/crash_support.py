"""Support for the process-kill tests (P1 Step 2 Stage 7). Test helper only; application code is not touched.

Isolation: every crash test runs against a dedicated DISPOSABLE database `novapay_crash_p1`, created next to the test
database with `CREATE DATABASE` (only if it does not exist), migrated with scripts/migrate.py and seeded. It is never
dropped or truncated by this code (tests use unique users/keys), and the worker process refuses to start against any
database not named `novapay_crash_*`. The main `novapay` database and the regular test database are never used for a kill.
"""

import json
import os
import queue
import subprocess
import sys
import threading
import time
import uuid
from decimal import Decimal
from pathlib import Path

import psycopg
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

CRASH_DB = "novapay_crash_p1"
HERE = Path(__file__).resolve().parent
ROOT = next(p for p in (HERE.parents[1], HERE.parents[0]) if (p / "migrations").is_dir())
WORKER = HERE / "crash_worker.py"
APP_PARENT = HERE.parent                      # directory that contains the `src` package (the repository root or /app)


def crash_url() -> str:
    url = make_url(os.environ["DATABASE_URL"]).set(database=CRASH_DB)
    assert url.database.startswith("novapay_crash_") and url.database != "novapay"
    return url.render_as_string(hide_password=False)


def _libpq(url: str) -> str:
    return url.replace("postgresql+psycopg://", "postgresql://", 1)


def ensure_crash_db() -> str:
    """Create the disposable database if missing, then migrate + seed it. Never drops anything."""
    url = crash_url()
    admin = make_url(url).set(database="postgres").render_as_string(hide_password=False)
    with psycopg.connect(_libpq(admin), autocommit=True) as conn:
        exists = conn.execute("SELECT 1 FROM pg_database WHERE datname = %s", (CRASH_DB,)).fetchone()
        if not exists:
            conn.execute(f'CREATE DATABASE "{CRASH_DB}"')
    env = {**os.environ, "DATABASE_URL": url}
    done = subprocess.run([sys.executable, str(ROOT / "scripts" / "migrate.py"), "up", "--seed"], env=env,
                          capture_output=True, text=True, timeout=600)
    assert done.returncode == 0, done.stdout[-1500:] + done.stderr[-1500:]
    return url


_engines = {}


def session(url: str):
    eng = _engines.get(url)
    if eng is None:
        eng = _engines[url] = create_engine(url, pool_pre_ping=True)
    return sessionmaker(bind=eng)()


def q(url, sql, **p):
    db = session(url)
    try:
        return db.execute(text(sql), p).all()
    finally:
        db.close()


def scalar(url, sql, **p):
    rows = q(url, sql, **p)
    return rows[0][0] if rows else None


# ------------------------------------------------------------------ data helpers (disposable DB only)
def make_wallet(url, owner, currency="INR") -> int:
    code = {"INR": "1001", "USD": "1002", "EUR": "1003"}[currency]
    db = session(url)
    try:
        cat = db.execute(text("SELECT id FROM account_catalog WHERE account_code = :c"), {"c": code}).scalar_one()
        wid = db.execute(text("""INSERT INTO financial_accounts (account_number, catalog_id, owner_reference, currency, status)
                                 VALUES (:n, :c, :o, :cur, 'ACTIVE') RETURNING id"""),
                         {"n": f"CRASH-{uuid.uuid4().hex[:12]}", "c": cat, "o": owner, "cur": currency}).scalar_one()
        db.commit()
        return wid
    finally:
        db.close()


def make_biller(url, fee="0") -> str:
    bid = f"B-{uuid.uuid4().hex[:10]}"
    db = session(url)
    try:
        db.execute(text("INSERT INTO billers (biller_id, name, status, convenience_fee) VALUES (:b, 'Crash test biller', "
                        "'ACTIVE', :f)"), {"b": bid, "f": fee})
        db.commit()
    finally:
        db.close()
    return bid


def add_rate(url, base, quote, rate, source="CRASHTEST"):
    """Insert a fresh, valid exchange-rate snapshot (additive; the latest one wins for a new FX request)."""
    from decimal import Decimal as D
    r = D(str(rate))
    db = session(url)
    try:
        db.execute(text("""INSERT INTO exchange_rate_snapshots (base_currency, quote_currency, rate, inverse_rate, source,
                                                                captured_at, valid_from)
                           VALUES (:b, :q, :r, :i, :s, now(), now() - interval '1 second')"""),
                   {"b": base, "q": quote, "r": r, "i": (D(1) / r).quantize(D("0.00000001")), "s": source})
        db.commit()
    finally:
        db.close()


def fx_body(source, target, amount="1000.00"):
    return {"transaction_type": "FX_CONVERSION", "payload": {"source_account_id": source, "target_account_id": target,
            "amount": amount, "purpose_code": "TRAVEL"}}


def deposit_body(account_id, amount="1000.00"):
    return {"transaction_type": "CUSTOMER_DEPOSIT", "payload": {"account_id": account_id, "amount": amount,
            "currency": "INR", "kyc_verified": True, "aml_screening": "CLEAR"}}


def p2p_body(sender, recipient, amount="100.00"):
    return {"transaction_type": "P2P_TRANSFER", "payload": {"sender_account_id": sender,
            "recipient_account_id": recipient, "amount": amount, "currency": "INR"}}


def bill_body(account_id, biller_id, reference, amount="250.00"):
    from datetime import datetime, timedelta, timezone
    due = (datetime.now(timezone.utc).date() + timedelta(days=5)).isoformat()
    return {"transaction_type": "BILL_PAYMENT", "payload": {"account_id": account_id, "biller_id": biller_id,
            "bill_reference": reference, "amount": amount, "currency": "INR", "due_date": due}}


# ------------------------------------------------------------------ worker processes
class Worker:
    """A real OS process running crash_worker.py. `kill()` terminates it without running any cleanup code."""

    def __init__(self, url, user, key, body, *, point="", workdir, go_file="", flags=()):
        self.release_file = str(Path(workdir) / f"release-{uuid.uuid4().hex}")
        body_file = Path(workdir) / f"body-{uuid.uuid4().hex}.json"
        body_file.write_text(json.dumps(body), encoding="utf-8")
        cmd = [sys.executable, str(WORKER), "--user", user, "--key", key, "--body-file", str(body_file),
               "--release-file", self.release_file]
        if point:
            cmd += ["--point", point]
        if go_file:
            cmd += ["--go-file", go_file]
        cmd += list(flags)
        env = {**os.environ, "DATABASE_URL": url, "PYTHONPATH": str(APP_PARENT), "PYTHONUNBUFFERED": "1"}
        self.proc = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=str(ROOT))
        self.lines: "queue.Queue[str]" = queue.Queue()
        self.log: list[str] = []
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self):
        for line in self.proc.stdout:
            self.log.append(line.rstrip("\n"))
            self.lines.put(line.rstrip("\n"))

    def wait_for(self, prefix, timeout=90):
        end = time.time() + timeout
        while time.time() < end:
            try:
                line = self.lines.get(timeout=0.2)
            except queue.Empty:
                if self.proc.poll() is not None and self.lines.empty():
                    break
                continue
            if line.startswith(prefix):
                return line
        raise AssertionError(f"worker never printed {prefix!r}; output={self.log}; "
                             f"stderr={self.proc.stderr.read() if self.proc.poll() is not None else '(running)'}")

    def result(self, timeout=120):
        """Wait for the final RESULT/APIERROR/CRASH line and return (kind, payload)."""
        end = time.time() + timeout
        while time.time() < end:
            for line in list(self.log):
                for kind in ("RESULT ", "APIERROR ", "CRASH ", "REFUSED "):
                    if line.startswith(kind):
                        self.proc.wait(timeout=30)
                        return kind.strip(), (json.loads(line[len(kind):]) if kind != "REFUSED " else line)
            if self.proc.poll() is not None and not any(l.startswith(("RESULT ", "APIERROR ", "CRASH ", "REFUSED ")) for l in self.log):
                time.sleep(0.2)
                if self.proc.poll() is not None:
                    raise AssertionError(f"worker exited without a result; output={self.log}; stderr={self.proc.stderr.read()}")
            time.sleep(0.05)
        raise AssertionError(f"timed out waiting for a result; output={self.log}")

    def release(self):
        Path(self.release_file).write_text("go")

    def kill(self):
        """Operating-system termination: TerminateProcess on Windows, SIGKILL on Linux."""
        self.proc.kill()
        self.proc.wait(timeout=30)
        return self.proc.returncode

    def alive(self):
        return self.proc.poll() is None


def run_once(url, user, key, body, *, workdir, point="", flags=()):
    w = Worker(url, user, key, body, point=point, workdir=workdir, flags=flags)
    return w.result()


# ------------------------------------------------------------------ evidence
def evidence(url, user, key, wallets=()):
    """What is persisted right now, from a fresh connection (so uncommitted work is, correctly, invisible)."""
    from src.services.audit_service import verify_chain
    prefix = f"{user}:{key}:g%"
    out = {
        "idempotency_rows": [dict(status=r[0], generation=r[1], journal_id=str(r[2]) if r[2] else None,
                                  failure_class=r[3], response_status=r[4])
                             for r in q(url, "SELECT status, generation, journal_id, failure_class, response_status "
                                             "FROM idempotency_keys WHERE user_id = :u AND idempotency_key = :k ORDER BY id",
                                        u=user, k=key)],
        "journals": [dict(journal_id=str(r[0]), status=r[1], key=r[2])
                     for r in q(url, "SELECT journal_id, status, idempotency_key FROM journal_transactions "
                                     "WHERE idempotency_key LIKE :p ORDER BY created_at", p=prefix)],
        "ledger_entries_for_request": q(url, "SELECT count(*) FROM ledger_entries WHERE idempotency_key LIKE :p", p=prefix)[0][0],
        "ledger_entries_total": q(url, "SELECT count(*) FROM ledger_entries")[0][0],
        "chain_head": tuple(q(url, "SELECT last_position, left(last_hash, 12) FROM ledger_chain_state WHERE id = 1")[0]),
        "balances": {w: str(q(url, "SELECT COALESCE(SUM(CASE WHEN l.entry_type='DEBIT' THEN l.amount ELSE -l.amount END), 0) "
                                   "FROM ledger_entries l JOIN journal_transactions j USING (journal_id) "
                                   "WHERE l.account_id = :a AND j.status = 'POSTED'", a=w)[0][0]) for w in wallets},
    }
    deb_cred = q(url, "SELECT l.currency, SUM(CASE WHEN l.entry_type='DEBIT' THEN l.amount ELSE 0 END), "
                      "SUM(CASE WHEN l.entry_type='CREDIT' THEN l.amount ELSE 0 END) FROM ledger_entries l "
                      "WHERE l.idempotency_key LIKE :p GROUP BY l.currency", p=prefix)
    out["debits_credits"] = {r[0].strip(): [str(r[1]), str(r[2])] for r in deb_cred}
    db = session(url)
    try:
        chain = verify_chain(db)
    finally:
        db.close()
    out["hash_chain"] = {k: chain[k] for k in ("status", "failed_checks", "verified_entries", "ledger_total_entries")}
    return out


def balances_of(url, wallet) -> Decimal:
    return Decimal(q(url, "SELECT COALESCE(SUM(CASE WHEN l.entry_type='DEBIT' THEN l.amount ELSE -l.amount END), 0) "
                          "FROM ledger_entries l JOIN journal_transactions j USING (journal_id) "
                          "WHERE l.account_id = :a AND j.status = 'POSTED'", a=wallet)[0][0])
