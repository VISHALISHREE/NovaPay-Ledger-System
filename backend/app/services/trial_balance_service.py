"""Trial balance and snapshot reconciliation (spec A6.1, Day 4).

Correction of the spec's deliberate error: the printed query filtered on
`ledger_entries.status` and a non-existent `accounts` table. Here the POSTED
filter comes from journal_transactions, accounts come from the Chart of
Accounts, and balances are shown on each account's NORMAL side (debit-normal
for ASSET/EXPENSE, credit-normal otherwise). Each currency must balance
independently, so totals are reported per currency.
"""

from datetime import datetime, time, timezone
from decimal import Decimal

from sqlalchemy import text

from app.errors import bad_request

DEBIT_NORMAL = ("ASSET", "EXPENSE", "CONTRA_REVENUE")   # a contra-revenue account is debit-normal


def parse_as_of(value: str | None) -> datetime | None:
    """ISO date -> end of that UTC day (inclusive); ISO datetime -> as given."""

    if not value:
        return None
    try:
        if len(value) == 10:
            return datetime.combine(
                datetime.fromisoformat(value).date(), time.max,
                tzinfo=timezone.utc)
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise bad_request(
            "as_of_date must be an ISO-8601 date or datetime.",
            {"as_of_date": value})
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


_LEDGER_SQL = """
SELECT ac.account_code, ac.account_name, ac.account_type, fa.currency,
       COALESCE(SUM(le.amount) FILTER (WHERE le.entry_type = 'DEBIT'), 0)  AS total_debits,
       COALESCE(SUM(le.amount) FILTER (WHERE le.entry_type = 'CREDIT'), 0) AS total_credits
FROM financial_accounts fa
JOIN account_catalog ac ON ac.id = fa.catalog_id
LEFT JOIN (
    SELECT l.account_id, l.entry_type, l.amount
    FROM ledger_entries l
    JOIN journal_transactions jt ON jt.journal_id = l.journal_id
    WHERE jt.status = 'POSTED'
      AND (CAST(:as_of AS timestamptz) IS NULL
           OR l.effective_date <= CAST(:as_of AS timestamptz))
) le ON le.account_id = fa.id
GROUP BY ac.account_code, ac.account_name, ac.account_type, fa.currency
ORDER BY ac.account_code, fa.currency
"""

_SNAPSHOT_SQL = """
SELECT ac.account_code, ac.account_name, ac.account_type, fa.currency,
       COALESCE(SUM(bs.total_debits), 0)  AS total_debits,
       COALESCE(SUM(bs.total_credits), 0) AS total_credits
FROM financial_accounts fa
JOIN account_catalog ac ON ac.id = fa.catalog_id
LEFT JOIN balance_snapshots bs ON bs.account_id = fa.id
GROUP BY ac.account_code, ac.account_name, ac.account_type, fa.currency
ORDER BY ac.account_code, fa.currency
"""


def generate_trial_balance(db, as_of: datetime | None = None) -> dict:
    """Trial balance. Latest-state requests read the snapshot cache; any
    as-of request is computed from the ledger itself."""

    if as_of is None:
        rows = db.execute(text(_SNAPSHOT_SQL)).all()
        source = "balance_snapshots"
    else:
        rows = db.execute(text(_LEDGER_SQL), {"as_of": as_of}).all()
        source = "ledger_entries"

    accounts = []
    totals = {}

    for code, name, acct_type, currency, debits, credits in rows:
        debits, credits = Decimal(debits), Decimal(credits)
        net = debits - credits
        debit_normal = acct_type in DEBIT_NORMAL
        cur = currency.strip()

        accounts.append({
            "account_code": code,
            "account_name": name,
            "account_type": acct_type,
            "currency": cur,
            "total_debits": format(debits, ".4f"),
            "total_credits": format(credits, ".4f"),
            "net_balance": format(net, ".4f"),
            "balance": format(net if debit_normal else -net, ".4f"),
            "balance_side": "DEBIT" if debit_normal else "CREDIT",
        })

        t = totals.setdefault(
            cur, {"debits": Decimal("0"), "credits": Decimal("0")})
        t["debits"] += debits
        t["credits"] += credits

    by_currency = [
        {
            "currency": cur,
            "total_debits": format(t["debits"], ".4f"),
            "total_credits": format(t["credits"], ".4f"),
            "difference": format(t["debits"] - t["credits"], ".4f"),
            "balanced": t["debits"] == t["credits"],
        }
        for cur, t in sorted(totals.items())
    ]

    return {
        "as_of_date": as_of.isoformat() if as_of else None,
        "source": source,
        "accounts": accounts,
        "totals_by_currency": by_currency,
        "balanced": all(c["balanced"] for c in by_currency),
    }


def reconcile_snapshots(db, record: bool = False) -> dict:
    """Compare the snapshot cache against the ledger (Incident Card 4)."""

    rows = db.execute(text("""
        WITH ledger AS (
            SELECT l.account_id,
                   SUM(l.amount) FILTER (WHERE l.entry_type='DEBIT')  AS d,
                   SUM(l.amount) FILTER (WHERE l.entry_type='CREDIT') AS c,
                   COUNT(*) AS n
            FROM ledger_entries l
            JOIN journal_transactions jt ON jt.journal_id = l.journal_id
            WHERE jt.status = 'POSTED'
            GROUP BY l.account_id
        )
        SELECT COALESCE(l.account_id, s.account_id) AS account_id,
               COALESCE(l.d, 0), COALESCE(l.c, 0), COALESCE(l.n, 0),
               COALESCE(s.total_debits, 0), COALESCE(s.total_credits, 0),
               COALESCE(s.entry_count, 0)
        FROM ledger l
        FULL OUTER JOIN balance_snapshots s ON s.account_id = l.account_id
        WHERE COALESCE(l.d, 0) <> COALESCE(s.total_debits, 0)
           OR COALESCE(l.c, 0) <> COALESCE(s.total_credits, 0)
           OR COALESCE(l.n, 0) <> COALESCE(s.entry_count, 0)
        ORDER BY 1
    """)).all()

    mismatches = [
        {
            "account_id": r[0],
            "ledger_debits": format(Decimal(r[1]), ".4f"),
            "ledger_credits": format(Decimal(r[2]), ".4f"),
            "ledger_entries": r[3],
            "snapshot_debits": format(Decimal(r[4]), ".4f"),
            "snapshot_credits": format(Decimal(r[5]), ".4f"),
            "snapshot_entries": r[6],
        }
        for r in rows
    ]

    currency_mismatches = db.execute(text("""
        SELECT COUNT(*) FROM ledger_entries l
        JOIN journal_transactions jt ON jt.journal_id = l.journal_id
        JOIN financial_accounts fa ON fa.id = l.account_id
        WHERE jt.status = 'POSTED' AND TRIM(l.currency) <> TRIM(fa.currency)
    """)).scalar_one()

    trial = generate_trial_balance(db, as_of=datetime.now(timezone.utc))
    ok = not mismatches and trial["balanced"] and currency_mismatches == 0
    if record:
        record_check(db, "trial_balance_reconciliation", "OK" if ok else "DISCREPANCY",
                     f"snapshot_mismatches={len(mismatches)} "
                     f"currency_mismatches={currency_mismatches} balanced={trial['balanced']}")
    return {
        "status": "OK" if ok else "DISCREPANCY",
        "snapshot_mismatches": mismatches,
        "currency_mismatches": currency_mismatches,
        "ledger_trial_balance_balanced": trial["balanced"],
        "totals_by_currency": trial["totals_by_currency"],
    }


def record_check(db, name: str, status: str, detail: str | None = None) -> None:
    """Upsert the last-known result of an operational verification."""
    db.execute(text("""
        INSERT INTO system_checks (check_name, status, detail, checked_at)
        VALUES (:n, :s, :d, now())
        ON CONFLICT (check_name) DO UPDATE
        SET status = EXCLUDED.status, detail = EXCLUDED.detail, checked_at = now()"""),
        {"n": name, "s": status, "d": detail})
