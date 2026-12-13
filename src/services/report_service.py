"""Financial reports derived from POSTED ledger entries only (Stage 7).

Conventions (see docs/reporting.md):
* Only entries whose journal is POSTED are counted.
* Date filters apply to `effective_date` (the business date that the existing
  trial balance already uses); ties are ordered by `chain_position`.
* ASSET / EXPENSE are debit-normal; LIABILITY / EQUITY / REVENUE credit-normal.
* Everything is Decimal. SQL NUMERIC is read as Decimal and never cast to float.
* Reports are per currency; no cross-currency summing is done here.
* Account code 1001-1003 hold both customer wallets and NovaPay's own cash
  (ADR-006), so lines are split by holder (CUSTOMER / NOVAPAY).
"""

import csv
import io
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import text

from src.errors import ApiError, not_found

DEBIT_NORMAL = ("ASSET", "EXPENSE", "CONTRA_REVENUE")   # CONTRA_ASSET is credit-normal, CONTRA_REVENUE debit-normal
ZERO = Decimal("0")
CSV_ROW_LIMIT = 100_000


def f4(value: Decimal) -> str:
    return format(Decimal(value), ".4f")


def _account(db, account_id):
    row = db.execute(text("""
        SELECT fa.id, fa.account_number, fa.owner_reference, fa.currency,
               fa.status, ac.account_code, ac.account_name, ac.account_type
        FROM financial_accounts fa JOIN account_catalog ac ON ac.id = fa.catalog_id
        WHERE fa.id = :i"""), {"i": account_id}).mappings().first()
    if row is None:
        raise not_found("ACCOUNT_NOT_FOUND", f"Account {account_id} does not exist.",
                        {"account_id": account_id})
    return row


def _normal_entry(account_type: str) -> str:
    return "DEBIT" if account_type in DEBIT_NORMAL else "CREDIT"


# ---------------------------------------------------------------- balances

def balance_as_of(db, account_id, as_of: datetime | None = None) -> dict:
    """Authoritative balance of one account from the ledger (normal side)."""

    acct = _account(db, account_id)
    d, c, n = db.execute(text("""
        SELECT COALESCE(SUM(l.amount) FILTER (WHERE l.entry_type='DEBIT'), 0),
               COALESCE(SUM(l.amount) FILTER (WHERE l.entry_type='CREDIT'), 0),
               COUNT(l.entry_id)
        FROM ledger_entries l JOIN journal_transactions j USING (journal_id)
        WHERE l.account_id = :a AND j.status = 'POSTED'
          AND (CAST(:t AS timestamptz) IS NULL OR l.effective_date <= CAST(:t AS timestamptz))
    """), {"a": account_id, "t": as_of}).one()
    d, c = Decimal(d), Decimal(c)
    normal = _normal_entry(acct["account_type"])
    return {
        "account_id": acct["id"], "account_number": acct["account_number"],
        "account_code": acct["account_code"], "account_type": acct["account_type"],
        "currency": acct["currency"].strip(), "normal_side": normal,
        "as_of": as_of.isoformat() if as_of else None,
        "total_debits": f4(d), "total_credits": f4(c), "entry_count": n,
        "balance": f4(d - c if normal == "DEBIT" else c - d),
        "source": "ledger_entries",
    }


def account_balances(db, as_of=None, holder=None, currency=None,
                     account_code=None, page=1, page_size=100):
    """Per-financial-account balances (paginated) with normal-side balance."""

    where, p = ["1=1"], {"t": as_of}
    if holder == "NOVAPAY":
        where.append("fa.owner_reference = 'NOVAPAY_SYSTEM'")
    elif holder == "CUSTOMER":
        where.append("fa.owner_reference <> 'NOVAPAY_SYSTEM'")
    if currency:
        where.append("fa.currency = :cur"); p["cur"] = currency
    if account_code:
        where.append("ac.account_code = :code"); p["code"] = account_code
    clause = " AND ".join(where)

    sql = f"""
      SELECT fa.id, fa.account_number, ac.account_code, ac.account_name,
             ac.account_type, fa.currency, fa.owner_reference = 'NOVAPAY_SYSTEM' AS is_system,
             COALESCE(SUM(l.amount) FILTER (WHERE l.entry_type='DEBIT'), 0) AS d,
             COALESCE(SUM(l.amount) FILTER (WHERE l.entry_type='CREDIT'), 0) AS c
      FROM financial_accounts fa
      JOIN account_catalog ac ON ac.id = fa.catalog_id
      LEFT JOIN (
          SELECT l.account_id, l.entry_type, l.amount FROM ledger_entries l
          JOIN journal_transactions j USING (journal_id)
          WHERE j.status = 'POSTED'
            AND (CAST(:t AS timestamptz) IS NULL OR l.effective_date <= CAST(:t AS timestamptz))
      ) l ON l.account_id = fa.id
      WHERE {clause}
      GROUP BY fa.id, fa.account_number, ac.account_code, ac.account_name,
               ac.account_type, fa.currency, fa.owner_reference
      ORDER BY ac.account_code, fa.currency, fa.id"""
    total = db.execute(text(f"SELECT COUNT(*) FROM financial_accounts fa JOIN account_catalog ac ON ac.id = fa.catalog_id WHERE {clause}"), p).scalar_one()
    rows = db.execute(text(sql + " LIMIT :lim OFFSET :off"),
                      {**p, "lim": page_size, "off": (page - 1) * page_size}).all()
    out = []
    for i, num, code, name, typ, cur, is_sys, d, c in rows:
        d, c = Decimal(d), Decimal(c)
        out.append({
            "account_id": i, "account_number": num, "account_code": code,
            "account_name": name, "account_type": typ, "currency": cur.strip(),
            "holder": "NOVAPAY" if is_sys else "CUSTOMER",
            "total_debits": f4(d), "total_credits": f4(c),
            "balance": f4(d - c if typ in DEBIT_NORMAL else c - d),
            "balance_side": "DEBIT" if typ in DEBIT_NORMAL else "CREDIT"})
    return {"as_of": as_of.isoformat() if as_of else None, "page": page,
            "page_size": page_size, "total_accounts": total,
            "total_pages": -(-total // page_size), "accounts": out}


# --------------------------------------------------------------- statement

def _signed_sum(db, account_id, normal, start=None, end=None, before_start=False):
    """Normal-side signed sum of entries in a window (Decimal)."""
    cond = ["l.account_id = :a", "j.status = 'POSTED'"]
    p = {"a": account_id, "n": normal}
    if before_start:
        cond.append("l.effective_date < :s"); p["s"] = start
    else:
        if start is not None:
            cond.append("l.effective_date >= :s"); p["s"] = start
        if end is not None:
            cond.append("l.effective_date <= :e"); p["e"] = end
    total, n, deb, cred = db.execute(text(f"""
        SELECT COALESCE(SUM(CASE WHEN l.entry_type = :n THEN l.amount ELSE -l.amount END), 0),
               COUNT(*),
               COALESCE(SUM(l.amount) FILTER (WHERE l.entry_type='DEBIT'), 0),
               COALESCE(SUM(l.amount) FILTER (WHERE l.entry_type='CREDIT'), 0)
        FROM ledger_entries l JOIN journal_transactions j USING (journal_id)
        WHERE {' AND '.join(cond)}"""), p).one()
    return Decimal(total), n, Decimal(deb), Decimal(cred)


_STATEMENT_SQL = """
WITH base AS (
    SELECT l.chain_position, l.effective_date, l.journal_id, l.entry_type, l.amount,
           COALESCE(l.narrative, j.description) AS description,
           COALESCE(l.reference_id, j.reference_id) AS reference_id,
           j.transaction_type
    FROM ledger_entries l JOIN journal_transactions j USING (journal_id)
    WHERE l.account_id = :a AND j.status = 'POSTED'
      AND (CAST(:s AS timestamptz) IS NULL OR l.effective_date >= CAST(:s AS timestamptz))
      AND (CAST(:e AS timestamptz) IS NULL OR l.effective_date <= CAST(:e AS timestamptz))
), run AS (
    SELECT *, SUM(CASE WHEN entry_type = :n THEN amount ELSE -amount END)
              OVER (ORDER BY effective_date, chain_position
                    ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS cum
    FROM base)
SELECT * FROM run ORDER BY effective_date, chain_position
"""


def _entry_json(r, opening):
    return {
        "date": r["effective_date"].isoformat(),
        "journal_id": str(r["journal_id"]),
        "transaction_type": r["transaction_type"],
        "description": r["description"],
        "reference_id": str(r["reference_id"]) if r["reference_id"] else None,
        "chain_position": r["chain_position"],
        "debit": f4(r["amount"]) if r["entry_type"] == "DEBIT" else None,
        "credit": f4(r["amount"]) if r["entry_type"] == "CREDIT" else None,
        "running_balance": f4(opening + Decimal(r["cum"])),
    }

# Page-local variant of _STATEMENT_SQL (Stage 8). The full-range window above costs O(entries in
# range) for every page; here only the requested page is read (ordered index scan + LIMIT) and the
# running total of the rows BEFORE the page is summed separately (O(offset), index-only). The result
# must equal _STATEMENT_SQL row for row - tests/integration/test_statement_paging_stage8.py proves that.
_STATEMENT_FILTER = """
    FROM ledger_entries l JOIN journal_transactions j USING (journal_id)
    WHERE l.account_id = :a AND j.status = 'POSTED'
      AND (CAST(:s AS timestamptz) IS NULL OR l.effective_date >= CAST(:s AS timestamptz))
      AND (CAST(:e AS timestamptz) IS NULL OR l.effective_date <= CAST(:e AS timestamptz))
"""

_STATEMENT_PAGE_SQL = """
WITH page AS (
    SELECT l.chain_position, l.effective_date, l.journal_id, l.entry_type, l.amount,
           COALESCE(l.narrative, j.description) AS description,
           COALESCE(l.reference_id, j.reference_id) AS reference_id,
           j.transaction_type""" + _STATEMENT_FILTER + """
    ORDER BY l.effective_date, l.chain_position
    LIMIT :lim OFFSET :off
), run AS (
    SELECT *, :skip + SUM(CASE WHEN entry_type = :n THEN amount ELSE -amount END)
              OVER (ORDER BY effective_date, chain_position
                    ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS cum
    FROM page)
SELECT * FROM run ORDER BY effective_date, chain_position
"""

_STATEMENT_SKIP_SQL = """
SELECT COALESCE(SUM(CASE WHEN entry_type = :n THEN amount ELSE -amount END), 0) FROM (
    SELECT l.entry_type, l.amount""" + _STATEMENT_FILTER + """
    ORDER BY l.effective_date, l.chain_position
    LIMIT :off) skipped
"""


def account_statement(db, account_id, start=None, end=None, page=1, page_size=50):
    """Paginated statement; each page's running balance continues from the
    previous page because the running total is computed over the whole range
    (window function) and offset by the opening balance."""

    acct = _account(db, account_id)
    normal = _normal_entry(acct["account_type"])
    opening = (_signed_sum(db, account_id, normal, start, before_start=True)[0]
               if start is not None else ZERO)
    net, count, deb, cred = _signed_sum(db, account_id, normal, start, end)
    closing = opening + net

    offset = (page - 1) * page_size
    skip = (Decimal(db.execute(text(_STATEMENT_SKIP_SQL), {
        "a": account_id, "s": start, "e": end, "n": normal, "off": offset}).scalar_one())
        if offset else ZERO)
    rows = db.execute(text(_STATEMENT_PAGE_SQL), {
        "a": account_id, "s": start, "e": end, "n": normal,
        "lim": page_size, "off": offset, "skip": skip}).mappings().all()
    entries = [_entry_json(r, opening) for r in rows]

    page_opening = (Decimal(entries[0]["running_balance"])
                    - _delta(rows[0], normal)) if rows else opening
    page_closing = Decimal(entries[-1]["running_balance"]) if rows else page_opening

    return {
        "account": {"account_id": acct["id"], "account_number": acct["account_number"],
                    "account_code": acct["account_code"], "account_type": acct["account_type"],
                    "currency": acct["currency"].strip(), "normal_side": normal},
        "period": {"start": start.isoformat() if start else None,
                   "end": end.isoformat() if end else None, "date_field": "effective_date"},
        "opening_balance": f4(opening), "closing_balance": f4(closing),
        "total_debits": f4(deb), "total_credits": f4(cred),
        "pagination": {"page": page, "page_size": page_size, "total_entries": count,
                       "total_pages": -(-count // page_size) if count else 0},
        "page_opening_balance": f4(page_opening),
        "page_closing_balance": f4(page_closing),
        "entries": entries,
    }


def _delta(row, normal):
    return row["amount"] if row["entry_type"] == normal else -row["amount"]


_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _safe(value):
    """Neutralise spreadsheet formula injection in free-text cells."""
    if value is None:
        return ""
    s = str(value)
    return "'" + s if s.startswith(_FORMULA_PREFIXES) else s


CSV_HEADER = ["transaction_date", "transaction_id", "description", "reference_id",
              "debit", "credit", "running_balance", "currency"]


def statement_csv(db, account_id, start=None, end=None) -> str:
    acct = _account(db, account_id)
    normal = _normal_entry(acct["account_type"])
    opening = (_signed_sum(db, account_id, normal, start, before_start=True)[0]
               if start is not None else ZERO)
    count = _signed_sum(db, account_id, normal, start, end)[1]
    if count > CSV_ROW_LIMIT:
        raise ApiError(422, "VALIDATION_ERROR", "TXN_4220",
                       f"Statement has {count} rows; narrow the date range "
                       f"(limit {CSV_ROW_LIMIT}).", {"rows": count})

    rows = db.execute(text(_STATEMENT_SQL), {
        "a": account_id, "s": start, "e": end, "n": normal}).mappings().all()
    cur = acct["currency"].strip()
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\r\n", quoting=csv.QUOTE_MINIMAL)
    w.writerow(CSV_HEADER)
    for r in rows:
        e = _entry_json(r, opening)
        w.writerow([e["date"], e["journal_id"], _safe(e["description"]),
                    e["reference_id"] or "", e["debit"] or "", e["credit"] or "",
                    e["running_balance"], cur])
    return buf.getvalue()


# ----------------------------------------------------- P&L / balance sheet

def _net_by_account(db, types, start=None, end=None):
    rows = db.execute(text("""
        SELECT ac.account_code, ac.account_name, ac.account_type, ac.sub_type,
               fa.currency, (fa.owner_reference = 'NOVAPAY_SYSTEM') AS is_system,
               COALESCE(SUM(l.amount) FILTER (WHERE l.entry_type='DEBIT'), 0),
               COALESCE(SUM(l.amount) FILTER (WHERE l.entry_type='CREDIT'), 0)
        FROM ledger_entries l
        JOIN journal_transactions j USING (journal_id)
        JOIN financial_accounts fa ON fa.id = l.account_id
        JOIN account_catalog ac ON ac.id = fa.catalog_id
        WHERE j.status = 'POSTED' AND ac.account_type = ANY(:types)
          AND (CAST(:s AS timestamptz) IS NULL OR l.effective_date >= CAST(:s AS timestamptz))
          AND (CAST(:e AS timestamptz) IS NULL OR l.effective_date <= CAST(:e AS timestamptz))
        GROUP BY 1,2,3,4,5,6
        ORDER BY ac.account_code, fa.currency, is_system"""),
        {"types": list(types), "s": start, "e": end}).all()
    out = []
    for code, name, typ, sub, cur, is_sys, d, c in rows:
        d, c = Decimal(d), Decimal(c)
        out.append({"account_code": code, "account_name": name, "account_type": typ,
                    "sub_type": sub, "currency": cur.strip(),
                    "holder": "NOVAPAY" if is_sys else "CUSTOMER",
                    "debits": d, "credits": c,
                    "balance": d - c if typ in DEBIT_NORMAL else c - d})
    return out


def _public(line):
    return {k: (f4(v) if isinstance(v, Decimal) else v) for k, v in line.items()
            if k not in ("debits", "credits")} | {
        "total_debits": f4(line["debits"]), "total_credits": f4(line["credits"])}


def income_statement(db, start=None, end=None):
    lines = _net_by_account(db, ("REVENUE", "EXPENSE", "CONTRA_REVENUE"), start, end)
    cur = {}
    for ln in lines:
        s = cur.setdefault(ln["currency"], {"revenue": [], "expenses": [],
                                            "tr": ZERO, "te": ZERO})
        if ln["account_type"] == "REVENUE":
            s["revenue"].append(ln); s["tr"] += ln["balance"]
        elif ln["account_type"] == "CONTRA_REVENUE":      # sales returns reduce revenue
            s["revenue"].append({**ln, "balance": -ln["balance"], "contra": True}); s["tr"] -= ln["balance"]
        else:
            s["expenses"].append(ln); s["te"] += ln["balance"]
    result = []
    for currency in sorted(cur):
        s = cur[currency]
        net = s["tr"] - s["te"]
        result.append({
            "currency": currency,
            "revenue": [_public(x) for x in s["revenue"]],
            "total_revenue": f4(s["tr"]),
            "expenses": [_public(x) for x in s["expenses"]],
            "total_expenses": f4(s["te"]),
            "net_profit": f4(net),
            "result": "PROFIT" if net > 0 else "LOSS" if net < 0 else "BREAKEVEN"})
    return {"period": {"start": start.isoformat() if start else None,
                       "end": end.isoformat() if end else None,
                       "date_field": "effective_date"},
            "currencies": result}


def balance_sheet(db, as_of=None):
    as_of = as_of or datetime.now(timezone.utc)
    lines = _net_by_account(db, ("ASSET", "CONTRA_ASSET", "LIABILITY", "EQUITY"), None, as_of)
    pnl = _net_by_account(db, ("REVENUE", "EXPENSE", "CONTRA_REVENUE"), None, as_of)

    cur = {}
    def bucket(c):
        return cur.setdefault(c, {"assets": [], "liabilities": [], "equity": [],
                                  "ta": ZERO, "tl": ZERO, "te": ZERO, "earn": ZERO})
    for ln in lines:
        b = bucket(ln["currency"])
        if ln["account_type"] == "ASSET":
            b["assets"].append(ln); b["ta"] += ln["balance"]
        elif ln["account_type"] == "CONTRA_ASSET":        # e.g. allowance for doubtful accounts: reduces assets
            b["assets"].append({**ln, "balance": -ln["balance"], "contra": True}); b["ta"] -= ln["balance"]
        elif ln["account_type"] == "LIABILITY":
            b["liabilities"].append(ln); b["tl"] += ln["balance"]
        else:
            b["equity"].append(ln); b["te"] += ln["balance"]
    for ln in pnl:
        b = bucket(ln["currency"])
        b["earn"] += ln["balance"] if ln["account_type"] == "REVENUE" else -ln["balance"]   # EXPENSE and CONTRA_REVENUE reduce earnings

    result = []
    for currency in sorted(cur):
        b = cur[currency]
        equity_total = b["te"] + b["earn"]
        l_and_e = b["tl"] + equity_total
        diff = b["ta"] - l_and_e
        result.append({
            "currency": currency,
            "assets": [_public(x) for x in b["assets"]],
            "total_assets": f4(b["ta"]),
            "liabilities": [_public(x) for x in b["liabilities"]],
            "total_liabilities": f4(b["tl"]),
            "equity": [_public(x) for x in b["equity"]],
            "current_earnings_unclosed": f4(b["earn"]),
            "total_equity": f4(equity_total),
            "total_liabilities_and_equity": f4(l_and_e),
            "difference": f4(diff),
            "balanced": diff == 0})
    return {"as_of": as_of.isoformat(), "date_field": "effective_date",
            "equation": "Assets = Liabilities + Equity (incl. unclosed revenue - expense)",
            "currencies": result,
            "balanced": all(c["balanced"] for c in result)}
