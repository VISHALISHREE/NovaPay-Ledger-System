"""Read-only audit anomaly detection.

Every check is a deterministic SQL predicate over data the schema guarantees;
nothing here is statistical or guessed. Checks that the database constraints
should make impossible (e.g. duplicate keys) are still run, because they prove
the constraints are intact. Each check returns a count plus up to `limit`
sample rows so reports stay small on a large ledger.
"""

from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import text

from app import config
from app.services.audit_service import verify_chain

SAMPLE_LIMIT = 25

# severity: CRITICAL = ledger correctness / tampering, WARNING = needs review,
# INFO = heuristic (only with include_heuristics=true).
CHECKS = {
    "UNBALANCED_JOURNAL": ("CRITICAL",
        "Posted journal whose debits do not equal credits in some currency.",
        """
        SELECT l.journal_id::text AS journal_id, l.currency AS currency,
               SUM(CASE WHEN entry_type='DEBIT'  THEN amount ELSE 0 END)::text AS debits,
               SUM(CASE WHEN entry_type='CREDIT' THEN amount ELSE 0 END)::text AS credits
        FROM ledger_entries l
        GROUP BY l.journal_id, l.currency
        HAVING SUM(CASE WHEN entry_type='DEBIT' THEN amount ELSE -amount END) <> 0
        """),
    "DUPLICATE_LEDGER_IDEMPOTENCY_KEY": ("CRITICAL",
        "The same idempotency key appears on more than one ledger entry.",
        """
        SELECT idempotency_key, COUNT(*) AS entries
        FROM ledger_entries GROUP BY idempotency_key HAVING COUNT(*) > 1
        """),
    "DUPLICATE_JOURNAL_IDEMPOTENCY_KEY": ("CRITICAL",
        "The same idempotency key appears on more than one journal.",
        """
        SELECT idempotency_key, COUNT(*) AS journals
        FROM journal_transactions GROUP BY idempotency_key HAVING COUNT(*) > 1
        """),
    "INVALID_ACCOUNT_REFERENCE": ("CRITICAL",
        "Ledger entry references an account that does not exist.",
        """
        SELECT l.chain_position, l.account_id
        FROM ledger_entries l
        LEFT JOIN financial_accounts a ON a.id = l.account_id
        WHERE a.id IS NULL
        """),
    "ACCOUNT_CURRENCY_MISMATCH": ("CRITICAL",
        "Ledger entry currency differs from its account's currency.",
        """
        SELECT l.chain_position, l.account_id, l.currency AS entry_currency,
               a.currency AS account_currency
        FROM ledger_entries l JOIN financial_accounts a ON a.id = l.account_id
        WHERE TRIM(l.currency) <> TRIM(a.currency)
        """),
    "ORPHAN_LEDGER_ENTRY": ("CRITICAL",
        "Ledger entry whose journal does not exist.",
        """
        SELECT l.chain_position, l.journal_id::text AS journal_id
        FROM ledger_entries l
        LEFT JOIN journal_transactions j ON j.journal_id = l.journal_id
        WHERE j.journal_id IS NULL
        """),
    "POSTED_JOURNAL_WITHOUT_ENTRIES": ("CRITICAL",
        "POSTED journal that has no ledger entries.",
        """
        SELECT j.journal_id::text AS journal_id, j.transaction_type
        FROM journal_transactions j
        WHERE j.status IN ('POSTED','REVERSED')
          AND NOT EXISTS (SELECT 1 FROM ledger_entries l
                          WHERE l.journal_id = j.journal_id)
        """),
    "ENTRIES_ON_UNPOSTED_JOURNAL": ("CRITICAL",
        "Ledger entries exist for a journal that is still DRAFT.",
        """
        SELECT DISTINCT j.journal_id::text AS journal_id, j.status
        FROM journal_transactions j
        JOIN ledger_entries l ON l.journal_id = j.journal_id
        WHERE j.status = 'DRAFT'
        """),
    "POSTED_JOURNAL_WITHOUT_POSTED_AT": ("WARNING",
        "POSTED/REVERSED journal with no posted_at timestamp.",
        """
        SELECT journal_id::text AS journal_id, status
        FROM journal_transactions
        WHERE status IN ('POSTED','REVERSED') AND posted_at IS NULL
        """),
    "REVERSAL_ORIGINAL_MISSING": ("CRITICAL",
        "Reversal journal whose original journal does not exist.",
        """
        SELECT r.journal_id::text AS reversal_journal_id,
               r.reference_id::text AS original_journal_id
        FROM journal_transactions r
        LEFT JOIN journal_transactions o ON o.journal_id = r.reference_id
        WHERE r.transaction_type = 'REVERSAL' AND o.journal_id IS NULL
        """),
    "REVERSAL_OF_REVERSAL": ("CRITICAL",
        "A reversal that reverses another reversal.",
        """
        SELECT r.journal_id::text AS reversal_journal_id,
               r.reference_id::text AS original_journal_id
        FROM journal_transactions r
        JOIN journal_transactions o ON o.journal_id = r.reference_id
        WHERE r.transaction_type = 'REVERSAL' AND o.transaction_type = 'REVERSAL'
        """),
    "MULTIPLE_POSTED_REVERSALS": ("CRITICAL",
        "More than one POSTED reversal exists for one original journal.",
        """
        SELECT reference_id::text AS original_journal_id, COUNT(*) AS reversals
        FROM journal_transactions
        WHERE transaction_type = 'REVERSAL' AND status IN ('POSTED','REVERSED')
        GROUP BY reference_id HAVING COUNT(*) > 1
        """),
    "REVERSAL_AMOUNT_MISMATCH": ("CRITICAL",
        "A reversal's per-currency debit total differs from its original's.",
        """
        WITH t AS (
            SELECT journal_id, currency,
                   SUM(amount) FILTER (WHERE entry_type='DEBIT') AS d
            FROM ledger_entries GROUP BY journal_id, currency)
        SELECT r.journal_id::text AS reversal_journal_id,
               r.reference_id::text AS original_journal_id,
               tr.currency, tr.d::text AS reversal_debits, t_orig.d::text AS original_debits
        FROM journal_transactions r
        JOIN t tr ON tr.journal_id = r.journal_id
        JOIN t t_orig ON t_orig.journal_id = r.reference_id AND t_orig.currency = tr.currency
        WHERE r.transaction_type = 'REVERSAL' AND tr.d IS DISTINCT FROM t_orig.d
        """),
}

HEURISTICS = {
    "LARGE_ROUND_AMOUNT": ("INFO",
        "Single entry >= threshold that is an exact multiple of the round "
        "unit (a review prompt, not evidence of wrongdoing).",
        """
        SELECT chain_position, journal_id::text AS journal_id, amount::text AS amount,
               currency
        FROM ledger_entries
        WHERE amount >= :round_min AND MOD(amount, :round_unit) = 0
        """),
}


def _run(db, name, severity, description, sql, limit, params=None):
    p = params or {}
    count = db.execute(text(f"SELECT COUNT(*) FROM ({sql}) q"), p).scalar_one()
    samples = []
    if count:
        rows = db.execute(text(f"SELECT * FROM ({sql}) q LIMIT :lim"),
                          {**p, "lim": limit}).mappings().all()
        samples = [{k: (str(v) if not isinstance(v, (int, str, type(None))) else v)
                    for k, v in r.items()} for r in rows]
    return {"check": name, "severity": severity, "description": description,
            "count": count, "samples": samples}


def detect_anomalies(db, include_heuristics=False, limit=SAMPLE_LIMIT):
    """Run every check inside a read-only view of the data."""

    findings = [_run(db, n, sev, desc, sql, limit)
                for n, (sev, desc, sql) in CHECKS.items()]

    if include_heuristics:
        params = {"round_min": Decimal(config.AUDIT_ROUND_AMOUNT_MIN),
                  "round_unit": Decimal(config.AUDIT_ROUND_AMOUNT_UNIT)}
        findings += [_run(db, n, sev, desc, sql, limit, params)
                     for n, (sev, desc, sql) in HEURISTICS.items()]

    # Hash-chain anomalies come from the verifier (single source of truth).
    chain = verify_chain(db)
    chain_errors = chain["errors"]
    findings.append({
        "check": "HASH_CHAIN_INTEGRITY", "severity": "CRITICAL",
        "description": "Broken hash links, hash mismatches, position gaps or "
                       "chain-state disagreement.",
        "count": len(chain_errors),
        "samples": chain_errors[:limit]})

    triggered = [f for f in findings if f["count"]]
    by_sev = {"CRITICAL": 0, "WARNING": 0, "INFO": 0}
    for f in triggered:
        by_sev[f["severity"]] += f["count"]
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "status": ("CLEAN" if not by_sev["CRITICAL"] and not by_sev["WARNING"]
                   else "ANOMALIES_FOUND"),
        "checks_run": len(findings),
        "checks_triggered": len(triggered),
        "counts_by_severity": by_sev,
        "heuristics_included": include_heuristics,
        "findings": triggered,
        "checks": [f["check"] for f in findings],
    }
