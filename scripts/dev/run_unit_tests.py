#!/usr/bin/env python
"""Pre-commit hook: the database-free unit tests (hash-chain computation). The DB-backed suite runs in CI / `docker compose run tests`."""
import os
import subprocess
import sys
from pathlib import Path

root = Path(__file__).resolve().parents[2]
env = {**os.environ, "PYTHONPATH": str(root / "backend")}
env.setdefault("DATABASE_URL", "postgresql+psycopg://unit:unit@127.0.0.1:1/unit")   # never connected by these tests
sys.exit(subprocess.call([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", str(root / "backend/tests/test_hash_chain.py")], env=env, cwd=root / "backend"))
