"""Shared bootstrap for operator CLIs: import path + session helper."""

import os
import sys
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for candidate in (os.path.join(ROOT, "backend"), ROOT):
    if os.path.isdir(os.path.join(candidate, "app")) and candidate not in sys.path:
        sys.path.insert(0, candidate)


def require_database_url():
    if not os.getenv("DATABASE_URL"):
        print("ERROR: DATABASE_URL is not set.", file=sys.stderr)
        raise SystemExit(2)


def parse_month(value: str):
    try:
        y, m = value.split("-")
        y, m = int(y), int(m)
        assert 1 <= m <= 12 and 1970 <= y <= 2200
        return y, m
    except Exception:
        print("ERROR: month must look like YYYY-MM.", file=sys.stderr)
        raise SystemExit(2)


def parse_as_of(value):
    if not value:
        return None
    try:
        d = datetime.fromisoformat(value)
    except ValueError:
        print("ERROR: --as-of must be an ISO date/datetime.", file=sys.stderr)
        raise SystemExit(2)
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
