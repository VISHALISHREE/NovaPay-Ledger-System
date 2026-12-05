"""Stage 8: migration hygiene + clean-database build.

Static tests run everywhere. The clean-build test needs the docker CLI (it starts a
throw-away postgres container and removes it afterwards; no existing database is
touched) and is skipped when docker is unavailable, e.g. inside the tests container.
"""

import os
import re
import secrets
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

_here = Path(__file__).resolve()
# repo checkout: <root>/backend/tests/x.py ; container: /app/tests/x.py (migrations at /app/migrations)
ROOT = next(p for p in (_here.parents[2], _here.parents[1]) if (p / "migrations").is_dir())
MIG = ROOT / "migrations"
FILES = sorted(MIG.glob("*.sql"), key=lambda p: p.name)


def test_files_are_ordered_unique_and_named():
    names = [p.name for p in FILES]
    assert names == sorted(names)
    prefixes = [re.match(r"(\d+a?)_", n).group(1) for n in names]
    assert len(prefixes) == len(set(prefixes))
    assert len(FILES) >= 19


@pytest.mark.parametrize("path", [p for p in FILES if int(re.match(r"\d+", p.name).group()) >= 13],
                         ids=lambda p: p.name)
def test_stage8_migrations_document_rollback_or_forward_only(path):
    head = path.read_text(encoding="utf-8")[:3000].lower()
    assert "rollback" in head or "forward-only" in head, f"{path.name} lacks rollback notes"


def test_no_destructive_statements_against_ledger_in_new_migrations():
    bad = re.compile(r"\b(drop\s+table|truncate|delete\s+from)\s+(if\s+exists\s+)?"
                     r"(public\.)?(ledger_entries|journal_transactions|ledger_chain_state)\b", re.I)
    bad_trigger = re.compile(r"(disable\s+trigger|drop\s+trigger[^;]*prevent_ledger)", re.I)
    for p in FILES:
        text = "\n".join(l for l in p.read_text(encoding="utf-8").splitlines()
                         if not l.lstrip().startswith("--"))
        assert not bad.search(text), p.name
        assert not bad_trigger.search(text), p.name


def test_all_migrations_recorded_with_matching_checksums():
    import hashlib

    from app.database import SessionLocal
    from sqlalchemy import text

    db = SessionLocal()
    try:
        applied = dict(db.execute(text("SELECT filename, checksum FROM schema_migrations")).all())
    finally:
        db.close()
    for p in FILES:
        assert p.name in applied, f"{p.name} not applied"
        assert applied[p.name].strip() == hashlib.sha256(p.read_bytes()).hexdigest(), p.name


@pytest.mark.skipif(shutil.which("docker") is None, reason="docker CLI not available")
def test_clean_database_builds_from_migrations_and_is_idempotent():
    import psycopg

    name = f"np-migtest-{secrets.token_hex(4)}"
    pw = secrets.token_urlsafe(16)
    port = 55000 + secrets.randbelow(900)
    run = subprocess.run(
        ["docker", "run", "-d", "--rm", "--name", name, "-e", "POSTGRES_USER=np",
         "-e", f"POSTGRES_PASSWORD={pw}", "-e", "POSTGRES_DB=clean",
         "-p", f"127.0.0.1:{port}:5432", "postgres:16"],
        capture_output=True, text=True)
    if run.returncode != 0:
        pytest.skip(f"cannot start container: {run.stderr[:200]}")
    try:
        url = f"postgresql://np:{pw}@127.0.0.1:{port}/clean"
        for _ in range(60):
            try:
                psycopg.connect(url, connect_timeout=2).close()
                break
            except Exception:
                time.sleep(1)
        else:
            pytest.fail("container never became ready")
        env = {**os.environ, "DATABASE_URL": url.replace("postgresql://", "postgresql+psycopg://", 1),
               "NOVAPAY_DB_CONNECT_TIMEOUT": "10"}
        first = subprocess.run([sys.executable, str(ROOT / "scripts/migrate.py"), "up", "--seed"],
                               env=env, capture_output=True, text=True, timeout=300)
        assert first.returncode == 0, first.stdout[-800:] + first.stderr[-800:]
        assert first.stdout.count("APPLYING") == len(FILES)
        second = subprocess.run([sys.executable, str(ROOT / "scripts/migrate.py"), "up"],
                                env=env, capture_output=True, text=True, timeout=120)
        assert second.returncode == 0 and "APPLYING" not in second.stdout
        with psycopg.connect(url) as c:
            # immutability + hash-chain machinery present on a clean build
            trig = {r[0] for r in c.execute(
                "SELECT tgname FROM pg_trigger WHERE tgrelid='ledger_entries'::regclass AND NOT tgisinternal")}
            assert {"prevent_ledger_update", "prevent_ledger_delete"} <= trig
            assert c.execute("SELECT count(*) FROM ledger_entries").fetchone()[0] == 0
            assert c.execute("SELECT count(*) FROM ledger_chain_state").fetchone()[0] == 1
            assert c.execute("SELECT is_identity, identity_generation FROM information_schema.columns "
                             "WHERE table_name='ledger_entries' AND column_name='chain_position'"
                             ).fetchone() == ("YES", "BY DEFAULT")
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)


def test_no_transaction_marker_is_in_first_ten_lines_and_concurrent_ddl_has_it():
    for p in FILES:
        lines = p.read_text(encoding="utf-8").splitlines()
        sql = "\n".join(l for l in lines if not l.lstrip().startswith("--"))
        marker_at = [i for i, l in enumerate(lines) if "migrate: no-transaction" in l]
        if marker_at:
            assert marker_at[0] < 10, f"{p.name}: marker beyond line 10 is ignored by the runner"
        if re.search(r"CREATE\s+(UNIQUE\s+)?INDEX\s+CONCURRENTLY|DROP\s+INDEX\s+CONCURRENTLY", sql, re.I):
            assert marker_at, f"{p.name}: CONCURRENTLY needs the no-transaction marker"
