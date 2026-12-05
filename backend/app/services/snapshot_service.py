"""Immutable point-in-time balance snapshots (derived data, never authoritative).

A snapshot is cut at a ledger chain position. It stores per-account totals of
POSTED entries up to that position and can always be re-verified against the
ledger, which remains the source of truth.
"""

from decimal import Decimal

from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from app.errors import ApiError, not_found
from app.services.report_service import f4


def create_snapshot(db, actor, attempts=4):
    """Create a snapshot at the current chain head, or return the existing one
    for that position (duplicate protection). Returns (row, created).

    Runs REPEATABLE READ for a consistent cut; a concurrent creator makes the
    loser fail with a serialization error, so it retries in a fresh
    transaction, which then finds the winner's snapshot."""

    for attempt in range(attempts):
        try:
            return _create_snapshot_once(db, actor)
        except OperationalError as exc:
            db.rollback()
            if "could not serialize" not in str(exc) or attempt == attempts - 1:
                raise


def _create_snapshot_once(db, actor):

    # Consistent read: chain head and aggregates from the same view.
    db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
    pos, last_hash = db.execute(text(
        "SELECT last_position, last_hash FROM ledger_chain_state WHERE id = 1")).one()

    existing = _set_at_position(db, pos)
    if existing:
        db.rollback()
        return existing, False

    count = db.execute(text("""
        SELECT COUNT(DISTINCT l.account_id)
        FROM ledger_entries l JOIN journal_transactions j USING (journal_id)
        WHERE j.status = 'POSTED' AND l.chain_position <= :p"""), {"p": pos}).scalar_one()
    sid = db.execute(text("""
        INSERT INTO balance_snapshot_sets (chain_position, chain_hash, account_count, created_by)
        VALUES (:p, :h, :n, :u)
        ON CONFLICT (chain_position) DO NOTHING RETURNING snapshot_id"""),
        {"p": pos, "h": last_hash, "n": count, "u": actor}).scalar()
    if sid is None:                       # lost a race: someone just created it
        db.rollback()
        return _set_at_position(db, pos), False

    n = db.execute(text("""
        INSERT INTO balance_snapshot_lines
            (snapshot_id, account_id, currency, total_debits, total_credits, entry_count)
        SELECT :sid, l.account_id, fa.currency,
               COALESCE(SUM(l.amount) FILTER (WHERE l.entry_type='DEBIT'), 0),
               COALESCE(SUM(l.amount) FILTER (WHERE l.entry_type='CREDIT'), 0),
               COUNT(*)
        FROM ledger_entries l
        JOIN journal_transactions j USING (journal_id)
        JOIN financial_accounts fa ON fa.id = l.account_id
        WHERE j.status = 'POSTED' AND l.chain_position <= :p
        GROUP BY l.account_id, fa.currency"""), {"sid": sid, "p": pos}).rowcount
    db.commit()
    row = _set_at_position(db, pos)
    assert n == count, "snapshot line count diverged from header"
    return row, True


def _set_at_position(db, pos):
    r = db.execute(text("SELECT * FROM balance_snapshot_sets WHERE chain_position = :p"),
                   {"p": pos}).mappings().first()
    return _header(db, r) if r else None


def _header(db, r):
    n = r["account_count"]
    return {"snapshot_id": str(r["snapshot_id"]), "chain_position": r["chain_position"],
            "chain_hash": r["chain_hash"].strip() if r["chain_hash"] else None,
            "account_count": n, "created_by": r["created_by"],
            "created_at": r["created_at"].isoformat()}


def list_snapshots(db, page=1, page_size=50):
    total = db.execute(text("SELECT COUNT(*) FROM balance_snapshot_sets")).scalar_one()
    rows = db.execute(text("""SELECT * FROM balance_snapshot_sets
        ORDER BY chain_position DESC LIMIT :l OFFSET :o"""),
        {"l": page_size, "o": (page - 1) * page_size}).mappings().all()
    return {"page": page, "page_size": page_size, "total": total,
            "snapshots": [_header(db, r) for r in rows]}


def get_snapshot(db, snapshot_id, account_id=None, page=1, page_size=100):
    r = db.execute(text("SELECT * FROM balance_snapshot_sets WHERE snapshot_id = :i"),
                   {"i": snapshot_id}).mappings().first()
    if r is None:
        raise not_found("SNAPSHOT_NOT_FOUND", "Snapshot not found.")
    cond, p = "snapshot_id = :i", {"i": snapshot_id}
    if account_id is not None:
        cond += " AND account_id = :a"; p["a"] = account_id
    total = db.execute(text(f"SELECT COUNT(*) FROM balance_snapshot_lines WHERE {cond}"), p).scalar_one()
    lines = db.execute(text(f"""SELECT account_id, currency, total_debits, total_credits, entry_count
        FROM balance_snapshot_lines WHERE {cond} ORDER BY account_id LIMIT :l OFFSET :o"""),
        {**p, "l": page_size, "o": (page - 1) * page_size}).all()
    return {**_header(db, r), "page": page, "page_size": page_size, "total_lines": total,
            "lines": [{"account_id": a, "currency": c.strip(), "total_debits": f4(d),
                       "total_credits": f4(cr), "entry_count": n}
                      for a, c, d, cr, n in lines]}


def verify_snapshot(db, snapshot_id):
    """Recompute from the ledger (entries up to the snapshot's position) and
    compare every line. The ledger wins; mismatches are reported, never fixed."""

    r = db.execute(text("SELECT * FROM balance_snapshot_sets WHERE snapshot_id = :i"),
                   {"i": snapshot_id}).mappings().first()
    if r is None:
        raise not_found("SNAPSHOT_NOT_FOUND", "Snapshot not found.")
    rows = db.execute(text("""
        WITH ledger AS (
            SELECT l.account_id, SUM(l.amount) FILTER (WHERE l.entry_type='DEBIT') d,
                   SUM(l.amount) FILTER (WHERE l.entry_type='CREDIT') c, COUNT(*) n
            FROM ledger_entries l JOIN journal_transactions j USING (journal_id)
            WHERE j.status='POSTED' AND l.chain_position <= :p GROUP BY l.account_id)
        SELECT COALESCE(l.account_id, s.account_id), COALESCE(l.d,0), COALESCE(l.c,0), COALESCE(l.n,0),
               s.total_debits, s.total_credits, s.entry_count
        FROM ledger l FULL OUTER JOIN
             (SELECT * FROM balance_snapshot_lines WHERE snapshot_id = :i) s
             ON s.account_id = l.account_id
        WHERE COALESCE(l.d,0) <> COALESCE(s.total_debits,0)
           OR COALESCE(l.c,0) <> COALESCE(s.total_credits,0)
           OR COALESCE(l.n,0) <> COALESCE(s.entry_count,0)
        ORDER BY 1"""), {"p": r["chain_position"], "i": snapshot_id}).all()
    mism = [{"account_id": a, "ledger_debits": f4(d), "ledger_credits": f4(c),
             "ledger_entries": n,
             "snapshot_debits": f4(sd) if sd is not None else None,
             "snapshot_credits": f4(sc) if sc is not None else None,
             "snapshot_entries": sn} for a, d, c, n, sd, sc, sn in rows]
    return {"snapshot_id": str(snapshot_id), "chain_position": r["chain_position"],
            "status": "CONSISTENT" if not mism else "INCONSISTENT",
            "mismatches": mism, "authoritative_source": "ledger_entries"}
