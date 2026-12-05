"""Versioned SQL migration runner for NovaPay.

Usage (PowerShell, from the repo root):

    python scripts/migrate.py status
    python scripts/migrate.py up                  # apply pending migrations
    python scripts/migrate.py up --seed           # ... then apply seeds/*.sql
    python scripts/migrate.py baseline 006        # record <= 006 as applied
                                                  # WITHOUT executing them

Design rules:
  * Migrations run in filename order, each in its own transaction.
  * Applied migrations are recorded with a SHA-256 checksum in
    schema_migrations. If an applied file is later edited, `status` and `up`
    report CHECKSUM_MISMATCH and `up` refuses to continue.
  * `baseline` exists for databases created before this runner existed. It
    only writes bookkeeping rows; it never touches ledger tables.
  * A file whose first lines contain `-- migrate: no-transaction` is executed
    one statement at a time outside any transaction block. This is REQUIRED
    for CREATE INDEX CONCURRENTLY (the zero-downtime index build). Such files
    must contain only simple `;`-terminated statements (no function bodies).
  * `rollback-info <prefix>` prints the documented rollback of a migration.
  * The runner never drops, truncates or deletes anything.
  * Database URL comes from DATABASE_URL (no credentials in this file).
"""

import argparse
import hashlib
import os
import sys
from pathlib import Path

import psycopg

ROOT = Path(__file__).resolve().parent.parent
MIGRATIONS_DIR = ROOT / "migrations"
SEEDS_DIR = ROOT / "seeds"

BOOKKEEPING_DDL = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    filename   TEXT PRIMARY KEY,
    checksum   CHAR(64) NOT NULL,
    applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    baselined  BOOLEAN NOT NULL DEFAULT FALSE
)
"""


def database_url() -> str:
    url = os.environ.get("DATABASE_URL")
    if not url:
        sys.exit("DATABASE_URL is not set.")
    # SQLAlchemy-style URL -> libpq URL.
    return url.replace("postgresql+psycopg://", "postgresql://", 1)


def checksum(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def migration_files() -> list[Path]:
    return sorted(MIGRATIONS_DIR.glob("*.sql"), key=lambda p: p.name)


NO_TX_MARKER = "-- migrate: no-transaction"


def split_statements(sql: str) -> list[str]:
    """Split a no-transaction migration into statements. Comment-only lines are
    dropped; statements end at a line that ends with ';'."""

    statements, current = [], []
    for line in sql.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("--"):
            continue
        current.append(line)
        if stripped.endswith(";"):
            statements.append("\n".join(current))
            current = []
    if current:
        raise ValueError("unterminated statement in no-transaction migration")
    return statements


def run_script(conn, sql: str) -> None:
    head = "\n".join(sql.splitlines()[:10])
    if NO_TX_MARKER in head:
        for statement in split_statements(sql):
            conn.execute(statement)
    else:
        conn.execute(sql)


def cmd_rollback_info(prefix: str) -> int:
    found = False
    for path in migration_files():
        if not path.name.startswith(prefix):
            continue
        found = True
        print(f"== {path.name}")
        lines = path.read_text(encoding="utf-8").splitlines()
        block, on = [], False
        for line in lines:
            if line.lower().lstrip("- ").startswith(("rollback", "forward-only")):
                on = True
            if on and line.startswith("--"):
                block.append(line)
            elif on:
                break
        print("\n".join(block) if block else "(no rollback in file header - see docs/migrations.md)")
    return 0 if found else 1


def applied(conn) -> dict[str, str]:
    rows = conn.execute("SELECT filename, checksum FROM schema_migrations").fetchall()
    return {name: csum.strip() for name, csum in rows}


def cmd_status(conn) -> int:
    done = applied(conn)
    problems = 0
    for path in migration_files():
        if path.name not in done:
            state = "PENDING"
        elif done[path.name] != checksum(path):
            state = "CHECKSUM_MISMATCH"
            problems += 1
        else:
            state = "APPLIED"
        print(f"{state:18} {path.name}")
    return 1 if problems else 0


def cmd_up(conn, seed: bool) -> int:
    done = applied(conn)
    for path in migration_files():
        if path.name in done:
            if done[path.name] != checksum(path):
                print(f"CHECKSUM_MISMATCH {path.name}: applied file was edited.")
                return 1
            continue
        print(f"APPLYING {path.name} ...", end=" ", flush=True)
        try:
            # Files carry their own BEGIN/COMMIT where needed; execute the
            # whole script, then record it in a separate transaction.
            run_script(conn, path.read_text(encoding="utf-8"))
            conn.execute(
                "INSERT INTO schema_migrations (filename, checksum) VALUES (%s, %s)",
                (path.name, checksum(path)),
            )
        except Exception as exc:
            conn.rollback()
            print("FAILED")
            print(f"  {exc}")
            return 1
        print("ok")

    if seed:
        # System accounts MUST be seeded first so account IDs match the
        # historical database (SYS-2001 = id 7). Others follow alphabetically.
        ordered = sorted(
            SEEDS_DIR.glob("*.sql"),
            key=lambda p: (p.name != "financial_accounts.sql", p.name),
        )
        for path in ordered:
            print(f"SEEDING  {path.name}")
            conn.execute(path.read_text(encoding="utf-8"))
    return 0


def cmd_baseline(conn, through: str) -> int:
    count = 0
    for path in migration_files():
        if path.name[: len(through)] > through:
            continue
        conn.execute(
            "INSERT INTO schema_migrations (filename, checksum, baselined) "
            "VALUES (%s, %s, TRUE) ON CONFLICT (filename) DO NOTHING",
            (path.name, checksum(path)),
        )
        count += 1
    print(f"Baselined {count} migration(s) through {through} (not executed).")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status")
    up = sub.add_parser("up")
    up.add_argument("--seed", action="store_true")
    base = sub.add_parser("baseline")
    base.add_argument("through", help="e.g. 006 - last migration prefix to record")
    rb = sub.add_parser("rollback-info")
    rb.add_argument("prefix", help="e.g. 013")
    args = parser.parse_args()

    if args.command == "rollback-info":
        return cmd_rollback_info(args.prefix)

    with psycopg.connect(database_url(), autocommit=True,
                        connect_timeout=int(os.environ.get("NOVAPAY_DB_CONNECT_TIMEOUT", "10"))) as conn:
        conn.execute(BOOKKEEPING_DDL)
        if args.command == "status":
            return cmd_status(conn)
        if args.command == "up":
            return cmd_up(conn, args.seed)
        return cmd_baseline(conn, args.through)


if __name__ == "__main__":
    sys.exit(main())
