#!/usr/bin/env python3
"""Rotate the PostgreSQL password of the compose database role WITHOUT printing it or losing data.

    python scripts/rotate_db_password.py                 # rotate (default: .env, service db, role novapay)
    python scripts/rotate_db_password.py --dry-run       # check prerequisites only; changes nothing

What it does (in this order, aborting and rolling back on any failure):
  1. reads the current POSTGRES_PASSWORD from the env file (never printed) and proves it works;
  2. generates a new random password (secrets.token_urlsafe) in memory;
  3. computes the SCRAM-SHA-256 verifier CLIENT-SIDE and runs ALTER ROLE with the verifier, so the plaintext
     password never reaches the server, its logs, a process argument list or this program's output;
  4. proves the new password works and the old one is rejected (re-applies the old verifier if not);
  5. writes the new password to the env file atomically, keeping the previous file as <env>.prev.
No database is dropped, reset or recreated; no table is touched. Afterwards recreate the app containers so
they pick up the new value:  docker compose up -d --force-recreate api
The env file and its .prev copy are git-ignored. Delete .prev once you have confirmed everything works.
Exit codes: 0 rotated (or dry-run ok), 1 refused/failed (nothing left half-changed), 2 usage.
"""
import argparse
import base64
import hashlib
import hmac
import os
import secrets
import subprocess
import sys
from pathlib import Path

import psycopg

ITERATIONS = 4096


def scram_verifier(password: str, salt: bytes | None = None, iterations: int = ITERATIONS) -> str:
    """PostgreSQL SCRAM-SHA-256 verifier (RFC 5802/7677). Password must be ASCII (SASLprep is then the identity)."""
    salt = salt or os.urandom(16)
    salted = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    client_key = hmac.new(salted, b"Client Key", hashlib.sha256).digest()
    stored_key = hashlib.sha256(client_key).digest()
    server_key = hmac.new(salted, b"Server Key", hashlib.sha256).digest()
    b64 = lambda b: base64.b64encode(b).decode()
    return f"SCRAM-SHA-256${iterations}:{b64(salt)}${b64(stored_key)}:{b64(server_key)}"


def read_env(path: Path) -> dict:
    out = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip() and not line.lstrip().startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def write_env(path: Path, key: str, value: str) -> None:
    lines, done = [], False
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.split("=", 1)[0].strip() == key:
            lines.append(f"{key}={value}"); done = True
        else:
            lines.append(line)
    if not done:
        lines.append(f"{key}={value}")
    tmp = path.with_name(path.name + ".new")
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    prev = path.with_name(path.name + ".prev")
    if path.exists():
        os.replace(path, prev)
    os.replace(tmp, path)


def connects(host, port, user, password, dbname) -> bool:
    try:
        with psycopg.connect(host=host, port=port, user=user, password=password, dbname=dbname,
                             connect_timeout=5):
            return True
    except psycopg.OperationalError:
        return False


def set_verifier(service: str, user: str, verifier: str) -> None:
    sql = f"ALTER ROLE \"{user}\" PASSWORD '{verifier}';"          # verifier is base64/ASCII: no quoting hazards
    r = subprocess.run(["docker", "compose", "exec", "-T", service, "psql", "-U", user, "-d", "postgres",
                        "-v", "ON_ERROR_STOP=1", "-q"], input=sql, text=True, capture_output=True)
    if r.returncode != 0:
        raise RuntimeError("ALTER ROLE failed (output suppressed to avoid leaking the verifier)")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--env-file", default=".env")
    ap.add_argument("--service", default="db")
    ap.add_argument("--db-user", default="novapay")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=int(os.getenv("DB_HOST_PORT", "5434")))
    ap.add_argument("--check-db", action="append", default=["novapay", "novapay_test"],
                    help="databases that must stay reachable (default: novapay novapay_test)")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)

    env = Path(a.env_file)
    if not env.exists():
        print("ERROR: env file not found."); return 2
    old = read_env(env).get("POSTGRES_PASSWORD", "")
    if not old:
        print("ERROR: POSTGRES_PASSWORD missing in env file."); return 2
    dbs = list(dict.fromkeys(a.check_db))

    for d in dbs:
        if not connects(a.host, a.port, a.db_user, old, d):
            print(f"REFUSED: current password does not work for database '{d}'. Nothing changed."); return 1
    print(f"current credential verified on {len(dbs)} database(s): {', '.join(dbs)}")
    if a.dry_run:
        print("dry-run: prerequisites ok, nothing changed."); return 0

    new = secrets.token_urlsafe(36)
    try:
        set_verifier(a.service, a.db_user, scram_verifier(new))
    except Exception as exc:
        print(f"FAILED: {exc}. Nothing changed."); return 1

    ok_new = all(connects(a.host, a.port, a.db_user, new, d) for d in dbs)
    old_rejected = not connects(a.host, a.port, a.db_user, old, dbs[0])
    if not (ok_new and old_rejected):
        try:
            set_verifier(a.service, a.db_user, scram_verifier(old))
            print("FAILED verification; previous password restored. Nothing changed.")
        except Exception:
            print("FAILED verification AND could not restore: the NEW password is active but not saved. "
                  "Reset it manually with docker compose exec (see docs/credential-rotation.md).")
        return 1

    write_env(env, "POSTGRES_PASSWORD", new)
    print(f"rotated: new credential verified on {len(dbs)} database(s); old credential rejected; "
          f"{env} updated (previous kept as {env.name}.prev).")
    print("next: docker compose up -d --force-recreate api   (then delete the .prev file)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
