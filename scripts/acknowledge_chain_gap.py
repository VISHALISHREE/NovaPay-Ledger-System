#!/usr/bin/env python3
"""Acknowledge a benign historical chain-position gap (append-only record).

A gap is acknowledged ONLY when the entry after it links (previous_hash) to the
entry before it, i.e. nothing was removed from the hash chain. The script
re-proves that itself; it never alters ledger_entries.

  python scripts/acknowledge_chain_gap.py --start 26226 --end 26227 \
      --reason "identity values burned by rolled-back deadlock victims" --by ADMIN-ops

Exit codes: 0 recorded/already recorded, 1 refused, 2 usage.
"""
import argparse
import json
import sys

import _cli_common as c

c.require_database_url()
from sqlalchemy import text  # noqa: E402

from src.database import SessionLocal  # noqa: E402


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--start", type=int, required=True, help="first missing position")
    ap.add_argument("--end", type=int, required=True, help="last missing position")
    ap.add_argument("--reason", required=True)
    ap.add_argument("--by", required=True)
    a = ap.parse_args(argv)
    if a.start > a.end or a.start < 2:
        print("ERROR: invalid range.", file=sys.stderr)
        return 2

    db = SessionLocal()
    try:
        present = db.execute(text(
            "SELECT count(*) FROM ledger_entries "
            "WHERE chain_position BETWEEN :s AND :e"), {"s": a.start, "e": a.end}).scalar()
        if present:
            print(f"REFUSED: {present} entries exist inside the range; it is not a gap.")
            return 1
        before = db.execute(text(
            "SELECT chain_position, hash FROM ledger_entries "
            "WHERE chain_position = :p"), {"p": a.start - 1}).first()
        after = db.execute(text(
            "SELECT chain_position, previous_hash FROM ledger_entries "
            "WHERE chain_position = :p"), {"p": a.end + 1}).first()
        if not before or not after:
            print("REFUSED: entries bordering the gap are missing.")
            return 1
        if after[1] != before[1]:
            print("REFUSED: hash link across the gap is BROKEN - possible deletion/tamper. "
                  "Treat as an incident (docs/incident-response.md).")
            return 1
        evidence = {"entry_before": before[0], "entry_after": after[0],
                    "hash_link_intact": True, "linking_hash": before[1]}
        db.execute(text(
            "INSERT INTO chain_gap_acknowledgements "
            "(gap_start, gap_end, reason, evidence, acknowledged_by) "
            "VALUES (:s, :e, :r, CAST(:ev AS jsonb), :b) "
            "ON CONFLICT (gap_start, gap_end) DO NOTHING"),
            {"s": a.start, "e": a.end, "r": a.reason, "ev": json.dumps(evidence), "b": a.by})
        db.commit()
        print(f"ACKNOWLEDGED gap {a.start}-{a.end}; hash link intact at {before[0]} -> {after[0]}.")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
