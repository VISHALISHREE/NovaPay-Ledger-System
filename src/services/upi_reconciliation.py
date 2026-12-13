"""Reconciliation engine: internal ledger versus an NPCI UPI settlement file (Part C, case study 1, question 4).

Input: the settlement file's lines, each with `rrn` (retrieval reference / UTR, the key NPCI and the banks share), `amount`,
`currency` (INR), `direction` (IN = credit to NovaPay customers, OUT = debit), `timestamp` (ISO-8601) and optionally
`txn_id`. Internal side: external-facing customer movements in the period (bank deposits, withdrawals, QR payments, closure
sweeps), principal lines only; the reference is `metadata.bank_reference` / `rrn` / `utr`, else the journal id.

Matching runs in passes, each pass consuming only what the earlier passes left over, so a strong key is never overridden by a
weaker guess:

  1. KEY      same rrn (or txn_id / journal id) AND same amount, currency and direction  -> MATCHED
              same key but a differing amount / direction / currency                      -> KEY_MATCH_*_MISMATCH (a human decides)
  2. WINDOW   same amount, currency and direction, timestamps within `window_minutes`; one-to-one, nearest timestamp first
              (ties are never guessed: equally close candidates stay unmatched)           -> MATCHED_BY_WINDOW
  3. GROUP    one external line equals the sum of 2..`MAX_GROUP` internal movements (same currency and direction, within the
              window of the line) - batched settlement credits                           -> MATCHED_AS_GROUP
  4. EXCEPTIONS everything left: external lines -> MISSING_IN_LEDGER, internal movements -> MISSING_IN_EXTERNAL, repeated rrn ->
              DUPLICATE_EXTERNAL_REFERENCE, each with its age (hours since the timestamp, relative to `as_of`) and an ageing
              bucket (<24h, 1-3d, >3d) so operations can work the oldest first.

The report is read-only: it never edits or posts to the ledger (a difference is corrected by a new journal, never an edit).
The exceptions are recomputed on every run from immutable data, so a persistent queue table is not needed to keep them honest.
"""

from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from itertools import combinations

from sqlalchemy import text

from src.errors import validation_error

TYPES = ("CUSTOMER_DEPOSIT", "CUSTOMER_WITHDRAWAL", "MERCHANT_PAYMENT_QR", "ACCOUNT_CLOSURE_SWEEP")
REF_KEYS = ("rrn", "utr", "bank_reference")
MAX_ITEMS = 5000
MAX_GROUP = 4
MAX_GROUP_CANDIDATES = 24


def _f4(v) -> str:
    return format(Decimal(v), ".4f")


def _ts(value, field):
    if value in (None, ""):
        return None
    try:
        t = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        raise validation_error(f"{field} must be an ISO-8601 timestamp.")
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def parse_settlement_file(raw) -> list[dict]:
    if not isinstance(raw, list) or not raw:
        raise validation_error("items must be a non-empty list of settlement lines.")
    if len(raw) > MAX_ITEMS:
        raise validation_error(f"At most {MAX_ITEMS} lines per run.")
    out = []
    for i, it in enumerate(raw):
        if not isinstance(it, dict):
            raise validation_error(f"items[{i}] must be an object.")
        rrn = str(it.get("rrn") or it.get("txn_id") or "").strip()
        if not rrn:
            raise validation_error(f"items[{i}].rrn is required.")
        direction = str(it.get("direction", "")).upper()
        if direction not in ("IN", "OUT"):
            raise validation_error(f"items[{i}].direction must be IN or OUT.")
        try:
            amount = Decimal(str(it.get("amount")))
        except (InvalidOperation, ValueError):
            raise validation_error(f"items[{i}].amount must be a decimal string.")
        if isinstance(it.get("amount"), float) or amount <= 0:
            raise validation_error(f"items[{i}].amount must be a positive decimal string (never a float).")
        cur = str(it.get("currency", "INR")).upper()
        out.append({"rrn": rrn, "txn_id": str(it.get("txn_id") or ""), "amount": amount, "currency": cur,
                    "direction": direction, "timestamp": _ts(it.get("timestamp"), f"items[{i}].timestamp")})
    return out


def _movements(db, start, end):
    rows = db.execute(text("""
        SELECT j.journal_id, j.transaction_type, j.posted_at, trim(l.currency) AS cur, l.amount, l.entry_type, l.metadata
        FROM journal_transactions j
        JOIN ledger_entries l ON l.journal_id = j.journal_id
        JOIN financial_accounts f ON f.id = l.account_id
        JOIN account_catalog c ON c.id = f.catalog_id
        WHERE j.status = 'POSTED' AND j.transaction_type = ANY(:types)
          AND f.owner_reference <> 'NOVAPAY_SYSTEM' AND c.account_code IN ('1001','1002','1003')
          AND COALESCE(l.metadata->>'component', 'PRINCIPAL') = 'PRINCIPAL'
          AND NOT EXISTS (SELECT 1 FROM journal_transactions r WHERE r.transaction_type = 'REVERSAL' AND r.status = 'POSTED'
                          AND r.reference_id = j.journal_id)
          AND (CAST(:s AS timestamptz) IS NULL OR j.posted_at >= :s) AND (CAST(:e AS timestamptz) IS NULL OR j.posted_at <= :e)
        ORDER BY j.posted_at, j.journal_id"""), {"types": list(TYPES), "s": start, "e": end}).mappings().all()
    out = []
    for r in rows:
        meta = r["metadata"] or {}
        key = next((str(meta[k]) for k in REF_KEYS if meta.get(k)), None)
        out.append({"journal_id": str(r["journal_id"]), "type": r["transaction_type"], "key": key or str(r["journal_id"]),
                    "alt_key": str(r["journal_id"]), "currency": r["cur"], "amount": Decimal(r["amount"]),
                    "direction": "IN" if r["entry_type"] == "DEBIT" else "OUT", "posted_at": r["posted_at"]})
    return out


def _bucket(hours):
    return "<24h" if hours < 24 else ("1-3d" if hours < 72 else ">3d")


def reconcile(db, raw_items, start=None, end=None, window_minutes: int = 15, as_of: datetime | None = None) -> dict:
    items = parse_settlement_file(raw_items)
    as_of = as_of or datetime.now(timezone.utc)
    window = timedelta(minutes=window_minutes)
    moves = _movements(db, start, end)
    free_moves = {m["journal_id"]: m for m in moves}
    matches, exceptions = [], []

    # --- pass 0: duplicate rrn in the file (the first line keeps its claim; the repeats are exceptions)
    seen, pending = set(), []
    for it in items:
        if it["rrn"] in seen:
            exceptions.append({"status": "DUPLICATE_EXTERNAL_REFERENCE", "rrn": it["rrn"], "amount": _f4(it["amount"]),
                               "currency": it["currency"], "direction": it["direction"],
                               "timestamp": it["timestamp"].isoformat() if it["timestamp"] else None})
        else:
            seen.add(it["rrn"])
            pending.append(it)

    def record(it, kind, m_list, pass_no):
        matches.append({"rrn": it["rrn"], "status": kind, "pass": pass_no, "amount": _f4(it["amount"]),
                        "currency": it["currency"], "direction": it["direction"],
                        "journals": [m["journal_id"] for m in m_list]})
        for m in m_list:
            free_moves.pop(m["journal_id"], None)

    # --- pass 1: key
    by_key: dict[str, list] = {}
    for m in moves:
        by_key.setdefault(m["key"], []).append(m)
        if m["alt_key"] != m["key"]:
            by_key.setdefault(m["alt_key"], []).append(m)
    rest = []
    for it in pending:
        cands = [m for k in {it["rrn"], it["txn_id"]} if k for m in by_key.get(k, []) if m["journal_id"] in free_moves]
        if not cands:
            rest.append(it)
            continue
        m = cands[0]
        if m["currency"] != it["currency"]:
            kind = "KEY_MATCH_CURRENCY_MISMATCH"
        elif m["direction"] != it["direction"]:
            kind = "KEY_MATCH_DIRECTION_MISMATCH"
        elif m["amount"] != it["amount"]:
            kind = "KEY_MATCH_AMOUNT_MISMATCH"
        else:
            kind = "MATCHED"
        record(it, kind, [m], 1)
        if kind != "MATCHED":
            matches[-1]["ledger_amount"] = _f4(m["amount"])
    pending = rest

    # --- pass 2: amount + direction + currency within the time window, one-to-one, nearest first, ties unmatched
    pairs = []
    for ii, it in enumerate(pending):
        if it["timestamp"] is None:
            continue
        for m in free_moves.values():
            if (m["currency"], m["direction"], m["amount"]) == (it["currency"], it["direction"], it["amount"]) \
                    and m["posted_at"] is not None and abs(m["posted_at"] - it["timestamp"]) <= window:
                pairs.append((abs(m["posted_at"] - it["timestamp"]), ii, m["journal_id"]))
    pairs.sort(key=lambda p: (p[0], p[1], p[2]))
    used_items, used_moves, rest_idx = set(), set(), set(range(len(pending)))
    by_dist: dict = {}
    for d, ii, jid in pairs:
        by_dist.setdefault((ii, "i"), []).append((d, jid))
        by_dist.setdefault((jid, "j"), []).append((d, ii))
    for d, ii, jid in pairs:
        if ii in used_items or jid in used_moves:
            continue
        # a tie (another free partner at the same distance for either side) is ambiguous: do not guess
        ambiguous = any(x[0] == d and x[1] != jid and x[1] not in used_moves for x in by_dist[(ii, "i")]) or \
            any(x[0] == d and x[1] != ii and x[1] not in used_items for x in by_dist[(jid, "j")])
        if ambiguous:
            continue
        used_items.add(ii)
        used_moves.add(jid)
        record(pending[ii], "MATCHED_BY_WINDOW", [free_moves[jid]], 2)
        rest_idx.discard(ii)
    pending = [pending[i] for i in sorted(rest_idx)]

    # --- pass 3: one external line = the sum of 2..MAX_GROUP internal movements (batched settlement credits)
    rest = []
    for it in pending:
        cands = [m for m in free_moves.values() if m["currency"] == it["currency"] and m["direction"] == it["direction"]
                 and m["amount"] < it["amount"] and it["timestamp"] is not None and m["posted_at"] is not None
                 and abs(m["posted_at"] - it["timestamp"]) <= window][:MAX_GROUP_CANDIDATES]
        found = None
        for k in range(2, MAX_GROUP + 1):
            for combo in combinations(cands, k):
                if sum(m["amount"] for m in combo) == it["amount"]:
                    found = list(combo)
                    break
            if found:
                break
        if found:
            record(it, "MATCHED_AS_GROUP", found, 3)
        else:
            rest.append(it)

    # --- pass 4: exceptions with age
    for it in rest:
        ts = it["timestamp"]
        hours = ((as_of - ts).total_seconds() / 3600) if ts else None
        exceptions.append({"status": "MISSING_IN_LEDGER", "rrn": it["rrn"], "amount": _f4(it["amount"]), "currency": it["currency"],
                           "direction": it["direction"], "timestamp": ts.isoformat() if ts else None,
                           "age_hours": round(hours, 1) if hours is not None else None,
                           "age_bucket": _bucket(hours) if hours is not None else "unknown"})
    for m in free_moves.values():
        hours = ((as_of - m["posted_at"]).total_seconds() / 3600) if m["posted_at"] else None
        exceptions.append({"status": "MISSING_IN_EXTERNAL", "journal_id": m["journal_id"], "type": m["type"], "key": m["key"],
                           "amount": _f4(m["amount"]), "currency": m["currency"], "direction": m["direction"],
                           "timestamp": m["posted_at"].isoformat() if m["posted_at"] else None,
                           "age_hours": round(hours, 1) if hours is not None else None,
                           "age_bucket": _bucket(hours) if hours is not None else "unknown"})
    exceptions.sort(key=lambda e: -(e.get("age_hours") or 0))                      # oldest first

    counts: dict = {}
    for r in matches + exceptions:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    clean = counts.get("MATCHED", 0) + counts.get("MATCHED_BY_WINDOW", 0) + counts.get("MATCHED_AS_GROUP", 0)
    attention = [r for r in matches if r["status"] not in ("MATCHED", "MATCHED_BY_WINDOW", "MATCHED_AS_GROUP")] + exceptions
    return {"source": "NPCI_UPI", "status": "RECONCILED" if not attention else "DISCREPANCIES",
            "external_lines": len(items), "ledger_movements": len(moves), "matched": clean,
            "counts": counts, "window_minutes": window_minutes, "matches": matches, "exceptions": exceptions,
            "exception_count": len(attention)}
