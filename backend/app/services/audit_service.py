import hashlib
import json

from decimal import Decimal
from datetime import datetime, date
from uuid import UUID

from sqlalchemy import select, text

from app.models.ledger import LedgerEntry, LedgerChainState
from app.utils.hash_chain import calculate_hash


def calculate_legacy_hash(entry_data, previous_hash):
    """Reproduce the original hash using its original Decimal scale."""

    def legacy_normalize(value):
        if isinstance(value, Decimal):
            return format(value, "f")

        if isinstance(value, (datetime, date)):
            return value.isoformat()

        if isinstance(value, UUID):
            return str(value)

        return value

    payload = {
        "entry_data": {
            key: legacy_normalize(value)
            for key, value in entry_data.items()
        },
        "previous_hash": previous_hash,
    }

    serialized = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
    )

    return hashlib.sha256(
        serialized.encode("utf-8")
    ).hexdigest()


HASH_PREFIX_LEN = 16


def _entry_data(entry):
    return {
        "journal_id": str(entry.journal_id),
        "account_id": int(entry.account_id),
        "entry_type": entry.entry_type,
        "amount": entry.amount,
        "currency": entry.currency.strip(),
        "effective_date": entry.effective_date,
        "created_by": entry.created_by,
        "reference_type": entry.reference_type,
        "reference_id": entry.reference_id,
        "narrative": entry.narrative,
        "metadata": entry.entry_metadata,
        "idempotency_key": entry.idempotency_key,
    }


def match_hash_format(entry, expected_previous_hash):
    """Return the hash format (CANONICAL / LEGACY_SCALE_n) that reproduces the
    stored entry hash, or None. Never alters stored data."""

    entry_data = _entry_data(entry)

    if calculate_hash(entry_data, expected_previous_hash) == entry.entry_hash:
        return "CANONICAL"

    # Historical compatibility: try the original Decimal scales 0..4.
    original_amount = entry.amount
    for scale in range(5):
        entry_data["amount"] = original_amount.quantize(
            Decimal("1").scaleb(-scale))
        if calculate_legacy_hash(
                entry_data, expected_previous_hash) == entry.entry_hash:
            return f"LEGACY_SCALE_{scale}"
    return None


def _new_formats():
    return {"CANONICAL": 0, **{f"LEGACY_SCALE_{i}": 0 for i in range(5)}}


def acknowledged_gaps(db):
    """Operator-acknowledged benign gaps as {(first_missing, last_missing)}.
    Tolerant of an absent table / exhausted test doubles (returns empty)."""

    try:
        rows = db.execute(text(
            "SELECT gap_start, gap_end FROM chain_gap_acknowledgements")).all()
        return {(int(a), int(b)) for a, b in rows}
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
        return set()


def check_chain_entries(entries, previous_hash=None, previous_position=0,
                        acknowledged=frozenset()):
    """Pure verification of an ordered run of ledger entries.

    `previous_hash` / `previous_position` describe the entry immediately before
    the run (None / 0 for the start of the ledger). Nothing is written.
    A position gap is accepted ONLY if its exact range is in `acknowledged`; the
    hash link across the gap is still verified, so a deleted entry cannot hide
    behind an acknowledgement. Returns (errors, verified_entries, formats,
    last_position, last_hash, scanned); acknowledged gaps seen are available via
    check_chain_entries.seen_gaps of the last call (list of (start, end)).
    """

    errors = []
    seen_gaps = []
    check_chain_entries.seen_gaps = seen_gaps
    formats = _new_formats()
    verified = scanned = 0
    expected_previous_hash = previous_hash
    last_position = previous_position
    last_hash = previous_hash

    for entry in entries:
        scanned += 1
        position = entry.chain_position

        if position != last_position + 1 and (last_position + 1, position - 1) in acknowledged:
            seen_gaps.append((last_position + 1, position - 1))
        elif position != last_position + 1:
            errors.append({
                "type": "INVALID_CHAIN_POSITION",
                "chain_position": position,
                "message": f"Expected position {last_position + 1}, "
                           f"found {position} (gap or reorder).",
            })
        last_position = position

        link_ok = entry.previous_hash == expected_previous_hash
        if not link_ok:
            errors.append({
                "type": "BROKEN_HASH_LINK",
                "chain_position": position,
                "message": "Previous hash does not match the expected hash.",
                "expected_previous_hash": (expected_previous_hash or "")[:HASH_PREFIX_LEN] or None,
                "stored_previous_hash": (entry.previous_hash or "")[:HASH_PREFIX_LEN] or None,
            })

        matched = match_hash_format(entry, expected_previous_hash)
        if matched is None:
            errors.append({
                "type": "HASH_MISMATCH",
                "chain_position": position,
                "message": "Stored hash does not match any supported hash format.",
            })
        elif link_ok:
            verified += 1
            formats[matched] += 1

        # Continue from the STORED hash; historical hashes are never replaced,
        # so one corrupted entry is reported once plus its immediate link.
        expected_previous_hash = entry.entry_hash
        last_hash = entry.entry_hash

    return errors, verified, formats, last_position, last_hash, scanned


def _summarise(errors):
    positions = sorted({e["chain_position"] for e in errors
                        if e.get("chain_position") is not None})
    return {"failed_positions": positions,
            "first_failed_position": positions[0] if positions else None}


def verify_ledger_integrity(db):
    """Verify the complete ledger (loads all entries; kept for compatibility
    and used by unit tests). See verify_chain for the streaming, date-aware
    verifier used by the API and CLI."""

    entries = db.execute(
        select(LedgerEntry).order_by(LedgerEntry.chain_position.asc())
    ).scalars().all()

    chain_state = db.execute(
        select(LedgerChainState).where(LedgerChainState.id == 1)
    ).scalar_one_or_none()

    if chain_state is None:
        return {
            "status": "FAILED",
            "total_entries": len(entries),
            "verified_entries": 0,
            "failed_checks": 1,
            "errors": [{
                "type": "MISSING_CHAIN_STATE",
                "message": "Ledger chain state record is missing.",
            }],
        }

    (errors, verified, formats, last_position, last_hash,
     _scanned) = check_chain_entries(entries, acknowledged=acknowledged_gaps(db))

    if chain_state.last_position != last_position:
        errors.append({
            "type": "CHAIN_POSITION_MISMATCH",
            "message": "Chain state position does not match the ledger.",
        })

    if chain_state.last_hash != (last_hash if entries else None):
        errors.append({
            "type": "CHAIN_HEAD_MISMATCH",
            "message": "Chain state hash does not match the final ledger entry.",
        })

    return {
        "status": "VERIFIED" if not errors else "FAILED",
        "total_entries": len(entries),
        "verified_entries": verified,
        "failed_checks": len(errors),
        "last_position": last_position,
        "last_hash": last_hash if entries else None,
        "verification_formats": formats,
        "errors": errors,
    }


def verify_chain(db, start=None, end=None, batch_size=5000):
    """Streaming verification of the whole ledger or a date-bounded slice.

    Boundary rule: `start`/`end` (timezone-aware datetimes, filtering the
    entry's recording time `created_at`) are translated into a chain-position
    span [first, last] = min/max position of matching entries, and the WHOLE
    contiguous span is verified. The entry at first-1 is the *anchor*: its
    stored hash is the expected previous hash of the first entry, so the
    slice is proven to link to the rest of the chain. The anchor's own content
    is verified by whichever run contains it. The chain-state record is always
    compared with the table-wide tail. Read-only.
    """

    where, params = [], {}
    if start is not None:
        where.append("created_at >= :start")
        params["start"] = start
    if end is not None:
        where.append("created_at <= :end")
        params["end"] = end
    clause = (" WHERE " + " AND ".join(where)) if where else ""

    first, last, matched = db.execute(text(
        "SELECT MIN(chain_position), MAX(chain_position), COUNT(*) "
        f"FROM ledger_entries{clause}"), params).one()

    tail = db.execute(text(
        "SELECT chain_position, hash FROM ledger_entries "
        "ORDER BY chain_position DESC LIMIT 1")).first()
    total_in_ledger = db.execute(
        text("SELECT COUNT(*) FROM ledger_entries")).scalar_one()

    errors = []
    verified = scanned = 0
    formats = _new_formats()
    anchor = None
    span = None
    gaps_seen = []
    acked = acknowledged_gaps(db)

    if first is not None:
        anchor_position, anchor_hash = 0, None
        if first > 1:
            row = db.execute(text(
                "SELECT chain_position, hash FROM ledger_entries "
                "WHERE chain_position = :p"), {"p": first - 1}).first()
            if row is None:
                errors.append({
                    "type": "MISSING_ANCHOR_ENTRY",
                    "chain_position": first - 1,
                    "message": "The entry immediately before the range is "
                               "missing; the range cannot be linked.",
                })
                anchor_position = first - 1
            else:
                anchor_position, anchor_hash = row[0], row[1].strip()
            anchor = {"chain_position": first - 1,
                      "hash": (anchor_hash or "")[:HASH_PREFIX_LEN] or None}

        stmt = (select(LedgerEntry)
                .where(LedgerEntry.chain_position.between(first, last))
                .order_by(LedgerEntry.chain_position.asc())
                .execution_options(yield_per=batch_size))
        stream = db.execute(stmt).scalars()
        errs, verified, formats, _lp, _lh, scanned = check_chain_entries(
            stream, anchor_hash, anchor_position, acknowledged=acked)
        errors.extend(errs)
        gaps_seen = list(check_chain_entries.seen_gaps)
        span = {"from": first, "to": last}

    # Chain state vs the table-wide tail (independent of the date range).
    state = db.execute(select(LedgerChainState).where(
        LedgerChainState.id == 1)).scalar_one_or_none()
    tail_position = tail[0] if tail else 0
    tail_hash = tail[1].strip() if tail else None
    if state is None:
        errors.append({"type": "MISSING_CHAIN_STATE",
                       "message": "Ledger chain state record is missing."})
    else:
        if state.last_position != tail_position:
            errors.append({
                "type": "CHAIN_POSITION_MISMATCH",
                "chain_position": tail_position or None,
                "message": f"Chain state says {state.last_position}; ledger "
                           f"tail is {tail_position}."})
        if (state.last_hash or None) != (tail_hash or None):
            errors.append({
                "type": "CHAIN_HEAD_MISMATCH",
                "chain_position": tail_position or None,
                "message": "Chain state hash does not match the final entry."})

    return {
        "status": "VERIFIED" if not errors else "FAILED",
        "scope": {
            "start": start.isoformat() if start else None,
            "end": end.isoformat() if end else None,
            "filter_field": "created_at",
            "entries_matching_dates": matched,
            "verified_span": span,
            "anchor": anchor,
        },
        "total_entries": scanned,
        "ledger_total_entries": total_in_ledger,
        "verified_entries": verified,
        "failed_checks": len(errors),
        "last_position": tail_position,
        "last_hash": tail_hash,
        "chain_state_checked": state is not None,
        "acknowledged_gaps": [{"first_missing": a, "last_missing": b} for a, b in gaps_seen],
        "verification_formats": formats,
        **_summarise(errors),
        "errors": errors,
    }
