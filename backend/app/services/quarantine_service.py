"""Hash-chain entry quarantine (spec A10.5: "if the hash chain verification fails for a single entry, quarantine that
entry and alert operations rather than halting all transaction processing").

What "quarantine" means here: the ledger is immutable, so the entry row is never touched. A failed verification is
recorded in `quarantined_entries` (append-style, with a release workflow), a CRITICAL ops alert is raised (one per
position), and the health endpoint reports the quarantine count. Transaction processing CONTINUES: posting never
depends on re-verifying history (it appends to the chain head held in ledger_chain_state), so one bad historical
entry cannot halt the platform. The quarantine list is the work queue for the integrity runbook.
"""

from sqlalchemy import text

from app.errors import bad_request, not_found
from app.services import ops_service
from app.services.audit_service import verify_chain

# error types that point at ONE entry (a position); chain-state / anchor problems have no single entry
ENTRY_ERRORS = ("HASH_MISMATCH", "BROKEN_HASH_LINK", "INVALID_CHAIN_POSITION", "CHAIN_POSITION_MISMATCH")


def scan_and_quarantine(db, actor, start=None, end=None):
    """Verify the chain (whole or date-bounded) and quarantine every failing entry. Never raises on integrity
    failures. Returns {"status", "scanned", "quarantined_now", "already_quarantined", "unlocatable_errors"}."""
    result = verify_chain(db, start, end)
    now_q, already, unlocated = [], [], []
    for err in result.get("errors", []):
        pos = err.get("chain_position")
        if err.get("type") not in ENTRY_ERRORS or pos is None:
            unlocated.append(err)
            continue
        entry = db.execute(text("SELECT entry_id, journal_id FROM ledger_entries WHERE chain_position = :p"),
                           {"p": pos}).first()
        if entry is None:                      # a missing entry: record the gap itself
            entry_id, journal_id = None, None
        else:
            entry_id, journal_id = entry[0], entry[1]
        row = db.execute(text("""
            INSERT INTO quarantined_entries (entry_id, chain_position, journal_id, reason, detail, detected_by)
            VALUES (COALESCE(:e, '00000000-0000-0000-0000-000000000000'::uuid), :p, :j, :r, :d, :a)
            ON CONFLICT (chain_position) WHERE status = 'QUARANTINED' DO NOTHING RETURNING quarantine_id"""),
            {"e": entry_id, "p": pos, "j": journal_id, "r": err["type"], "d": (err.get("message") or "")[:500],
             "a": actor}).first()
        db.commit()
        if row is None:
            already.append(pos)
            continue
        now_q.append(pos)
        ops_service.raise_alert(
            db, "CRITICAL", "HASH_CHAIN_QUARANTINE",
            f"Ledger entry at chain position {pos} failed hash-chain verification ({err['type']}) and was quarantined. "
            f"Transaction processing continues; follow docs/incident-responses/ledger-integrity-failure.md.",
            {"chain_position": pos, "error_type": err["type"]}, dedupe_key=f"quarantine:{pos}")
    if unlocated:
        ops_service.raise_alert(
            db, "CRITICAL", "HASH_CHAIN_INTEGRITY",
            f"Hash-chain verification reported {len(unlocated)} error(s) that cannot be tied to one entry "
            f"({', '.join(sorted({e.get('type', '?') for e in unlocated}))}).",
            {"errors": unlocated[:20]}, dedupe_key="quarantine:unlocated")
    return {"status": result["status"], "scanned": result.get("total_entries", result.get("verified_entries")),
            "quarantined_now": now_q, "already_quarantined": already, "unlocatable_errors": unlocated[:50]}


def list_quarantined(db, status="QUARANTINED"):
    rows = db.execute(text("""
        SELECT quarantine_id, entry_id, chain_position, journal_id, reason, detail, status, detected_by, detected_at,
               released_by, released_at, release_note
        FROM quarantined_entries WHERE (CAST(:s AS text) IS NULL OR status = :s) ORDER BY chain_position"""),
        {"s": status}).mappings().all()
    return [{k: (str(v) if k in ("quarantine_id", "entry_id", "journal_id") and v is not None
                 else v.isoformat() if hasattr(v, "isoformat") else v) for k, v in dict(r).items()} for r in rows]


def count_active(db) -> int:
    return db.execute(text("SELECT count(*) FROM quarantined_entries WHERE status = 'QUARANTINED'")).scalar_one()


def release(db, chain_position, actor, note):
    """Operator releases a quarantine after investigating (and, if needed, acknowledging a gap). Never edits the ledger."""
    if not note or not note.strip():
        raise bad_request("A release note is required.")
    row = db.execute(text("""
        UPDATE quarantined_entries SET status = 'RELEASED', released_by = :a, released_at = now(), release_note = :n
        WHERE chain_position = :p AND status = 'QUARANTINED' RETURNING quarantine_id"""),
        {"a": actor, "n": note.strip(), "p": chain_position}).first()
    if row is None:
        raise not_found("QUARANTINE_NOT_FOUND", f"No active quarantine at chain position {chain_position}.")
    db.execute(text("UPDATE ops_alerts SET status = 'RESOLVED', acknowledged_by = :a, acknowledged_at = now() "
                    "WHERE dedupe_key = :k AND status = 'OPEN'"), {"a": actor, "k": f"quarantine:{chain_position}"})
    db.commit()
    return {"quarantine_id": str(row[0]), "status": "RELEASED"}
