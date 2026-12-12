"""Regulatory, tamper-evident ledger export and its offline verifier (Part C, case studies 3 q4 and 5 q5).

A regulator asks for "every ledger entry for a period, with its audit trail, and proof that it is complete and unaltered".
The export is a single JSON document:

  manifest   - format, generated_at, the requested period, the entry count, the contiguous chain-position span, the ANCHOR
               (hash of the entry just before the span, so the span links to the rest of the chain), the table-wide chain
               head at export time, the server's own verification result, `entries_sha256` (digest of the canonical entry
               lines) and an optional HMAC-SHA256 signature of the manifest.
  entries    - EVERY entry in the span [first, last] (not only those whose effective_date is in the period, so the chain is
               contiguous); `in_period` marks the requested ones. Each entry carries the exact fields that were hashed, its
               stored previous_hash/hash and the hash format that reproduces it.

Integrity is proven WITHOUT trusting the server or the database: `verify_export` recomputes every entry hash from its
content, checks each entry's previous_hash against the preceding entry's hash (and the first against the anchor), checks
chain positions are strictly increasing, recomputes `entries_sha256` and verifies the signature if a key is supplied.
Editing, inserting, deleting or reordering any entry breaks the link or digest at a reported position. The signature
protects the manifest (the digest, the anchor and the head); the key is a shared secret held out of band, so the signature
proves the export was produced by NovaPay, not merely that it is internally consistent. Anchoring the head hash in an
external write-once store at each close would additionally defend against a database owner rewriting the whole chain
(documented limit, docs/case-studies/part-c-analysis.md section 3.1).
"""

import hashlib
import hmac
import json
from datetime import date, datetime, time, timezone
from decimal import Decimal

from sqlalchemy import select, text

from app import config
from app.errors import validation_error
from app.models.ledger import LedgerEntry
from app.services.audit_service import (
    _entry_data, calculate_legacy_hash, match_hash_format,
)
from app.utils.hash_chain import calculate_hash, normalize_value

FORMAT = "novapay-ledger-export/1"


def _line(row: dict) -> str:
    return json.dumps(row, sort_keys=True, separators=(",", ":"))


def _digest(rows: list[dict]) -> str:
    h = hashlib.sha256()
    for row in rows:
        h.update(_line(row).encode("utf-8"))
        h.update(b"\n")
    return h.hexdigest()


def _sign(manifest: dict, key: str) -> str:
    body = json.dumps({k: v for k, v in manifest.items() if k != "signature"}, sort_keys=True, separators=(",", ":"))
    return hmac.new(key.encode("utf-8"), body.encode("utf-8"), hashlib.sha256).hexdigest()


def _bounds(from_date: date, to_date: date):
    return (datetime.combine(from_date, time.min, tzinfo=timezone.utc),
            datetime.combine(to_date, time.max, tzinfo=timezone.utc))


def build_export(db, from_date: date, to_date: date, signing_key: str | None = None, key_id: str | None = None) -> dict:
    if from_date > to_date:
        raise validation_error("from_date must not be after to_date.")
    start, end = _bounds(from_date, to_date)
    first, last, n_period = db.execute(text(
        "SELECT MIN(chain_position), MAX(chain_position), COUNT(*) FROM ledger_entries "
        "WHERE effective_date BETWEEN :s AND :e"), {"s": start, "e": end}).one()
    head = db.execute(text("SELECT chain_position, hash FROM ledger_entries ORDER BY chain_position DESC LIMIT 1")).first()
    manifest = {"format": FORMAT, "generated_at": datetime.now(timezone.utc).isoformat(),
                "period": {"from": from_date.isoformat(), "to": to_date.isoformat(), "filter_field": "effective_date"},
                "chain_head": {"position": head[0], "hash": head[1].strip()} if head else None}
    rows: list[dict] = []
    server_errors: list[dict] = []
    if first is not None:
        span_n = db.execute(text("SELECT COUNT(*) FROM ledger_entries WHERE chain_position BETWEEN :a AND :b"),
                            {"a": first, "b": last}).scalar_one()
        if span_n > config.EXPORT_MAX_ENTRIES:
            raise validation_error(f"The period spans {span_n} entries; at most {config.EXPORT_MAX_ENTRIES} per export. "
                                   "Narrow the date range.")
        anchor = None
        if first > 1:
            a = db.execute(text("SELECT chain_position, hash FROM ledger_entries WHERE chain_position = :p"),
                           {"p": first - 1}).first()
            anchor = {"position": a[0], "hash": a[1].strip()} if a else {"position": first - 1, "hash": None}
        manifest["anchor"] = anchor
        prev_hash = anchor["hash"] if anchor else None
        stream = db.execute(select(LedgerEntry).where(LedgerEntry.chain_position.between(first, last))
                            .order_by(LedgerEntry.chain_position.asc()).execution_options(yield_per=5000)).scalars()
        for e in stream:
            fmt = match_hash_format(e, (e.previous_hash or None))
            if fmt is None:
                server_errors.append({"chain_position": e.chain_position, "type": "HASH_MISMATCH"})
            if (e.previous_hash or None) != prev_hash:
                server_errors.append({"chain_position": e.chain_position, "type": "BROKEN_LINK"})
            data = {k: normalize_value(v) for k, v in _entry_data(e).items()}
            row = {"chain_position": e.chain_position, "entry_id": str(e.entry_id), "data": data,
                   "posted_at": normalize_value(e.created_at), "previous_hash": e.previous_hash or None,
                   "hash": e.entry_hash.strip(), "hash_format": fmt or "UNKNOWN",
                   "in_period": start <= e.effective_date <= end}
            if fmt and fmt.startswith("LEGACY_SCALE_"):
                row["amount_hash_scale"] = int(fmt.rsplit("_", 1)[1])
            rows.append(row)
            prev_hash = e.entry_hash.strip()
    else:
        manifest["anchor"] = None
    manifest.update({
        "entries": len(rows), "entries_in_period": n_period,
        "span": {"first_chain_position": first, "last_chain_position": last} if first is not None else None,
        "entries_sha256": _digest(rows),
        "server_verification": {"status": "VERIFIED" if not server_errors else "FAILED", "errors": server_errors[:20]},
        "signature": None})
    if signing_key:
        manifest["signature"] = {"alg": "HMAC-SHA256", "key_id": key_id or "default", "value": _sign(manifest, signing_key)}
    return {"manifest": manifest, "entries": rows}


def verify_export(bundle: dict, signing_key: str | None = None) -> dict:
    """Offline verification (no database). Returns {"valid": bool, "errors": [...], "signature": ..., "first_failure"}."""
    errors: list[dict] = []
    try:
        manifest, rows = bundle["manifest"], bundle["entries"]
    except (KeyError, TypeError):
        return {"valid": False, "errors": [{"type": "MALFORMED_BUNDLE"}], "signature": "NOT_CHECKED", "first_failure": None}
    if manifest.get("format") != FORMAT:
        errors.append({"type": "UNKNOWN_FORMAT"})
    anchor = manifest.get("anchor")
    prev_hash = anchor["hash"] if anchor else None
    prev_pos = anchor["position"] if anchor else None
    for row in rows:
        pos = row.get("chain_position")
        data = row.get("data", {})
        if prev_pos is not None and pos is not None and pos <= prev_pos:
            errors.append({"chain_position": pos, "type": "POSITION_NOT_INCREASING"})
        if row.get("previous_hash") != prev_hash:
            errors.append({"chain_position": pos, "type": "BROKEN_LINK"})
        fmt = row.get("hash_format")
        if fmt == "CANONICAL":
            ok = calculate_hash(data, row.get("previous_hash")) == row.get("hash")
        elif isinstance(fmt, str) and fmt.startswith("LEGACY_SCALE_"):
            legacy = dict(data)
            legacy["amount"] = Decimal(data["amount"]).quantize(Decimal("1").scaleb(-int(row.get("amount_hash_scale", 4))))
            ok = calculate_legacy_hash(legacy, row.get("previous_hash")) == row.get("hash")
        else:
            ok = False
        if not ok:
            errors.append({"chain_position": pos, "type": "HASH_MISMATCH"})
        prev_hash, prev_pos = row.get("hash"), pos
    if _digest(rows) != manifest.get("entries_sha256"):
        errors.append({"type": "DIGEST_MISMATCH"})
    if manifest.get("entries") != len(rows):
        errors.append({"type": "ENTRY_COUNT_MISMATCH"})
    sig = manifest.get("signature")
    if sig is None:
        signature = "UNSIGNED"
    elif signing_key is None:
        signature = "NOT_CHECKED"
    elif hmac.compare_digest(sig.get("value", ""), _sign(manifest, signing_key)):
        signature = "VALID"
    else:
        signature = "INVALID"
        errors.append({"type": "SIGNATURE_INVALID"})
    first = next((e for e in errors if e.get("chain_position") is not None), errors[0] if errors else None)
    return {"valid": not errors, "errors": errors, "signature": signature, "first_failure": first,
            "entries_checked": len(rows)}
