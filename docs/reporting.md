# Reporting (Stage 7)

All reports are computed from the **immutable ledger**: `ledger_entries` joined
to `journal_transactions` with `status = 'POSTED'`. Snapshots are derived caches
and are never the authority; every figure below can be reproduced with plain SQL
over the ledger (the tests do exactly that).

Base path `/api/v1`. Amounts are JSON **strings** with four decimals
(`"1100.3200"`), computed with Python `Decimal` / PostgreSQL `NUMERIC`; no
floating point is used anywhere in the report path.

## Endpoints

| Method & path | Who | Purpose |
|---|---|---|
| `GET /trial-balance[?as_of_date]` | open (unchanged since Stage 2) | Totals per currency; per Chart-of-Accounts code. No date = snapshot cache; with date = ledger. |
| `GET /trial-balance/reconciliation` | open | Snapshot cache vs ledger, per-currency balance, currency mismatches |
| `GET /accounts/{id}/statement` | owner or admin | Paginated statement with running balance |
| `GET /accounts/{id}/statement.csv` | owner or admin | Whole date range as CSV |
| `GET /accounts/{id}/balance-history?as_of_date=` | owner or admin | Balance at a point in time (ledger) |
| `GET /reports/account-balances` | admin | Per-financial-account balances, paginated, filter by `holder`, `currency`, `account_code`, `as_of_date` |
| `GET /reports/income-statement[?start_date&end_date]` | admin | Profit and loss per currency |
| `GET /reports/balance-sheet[?as_of_date]` | admin | Assets, liabilities, equity per currency |
| `GET /reports/currency-exposure` | open (Stage 5) | Customer balances per currency with INR equivalent |
| `POST /reports/snapshots` | admin | Create an immutable snapshot at the chain head (201) or return the existing one (200, `created:false`) |
| `GET /reports/snapshots`, `/{id}` | admin | List / retrieve (`account_id`, `page`, `page_size`) |
| `GET /reports/snapshots/{id}/verify` | admin | Recompute from the ledger; 200 `CONSISTENT`, 409 `INCONSISTENT` |

Auth is the existing model: `X-User-Id`; `ADMIN`/`SYSTEM` prefixes are
administrative. Missing header 401; not allowed 403. The older open reports
(trial balance, reconciliation, exposure) keep their Stage 2/5 behaviour for
backward compatibility; consider gating them at the gateway in production.

Dates: `YYYY-MM-DD` (start = 00:00:00Z, end = 23:59:59.999999Z inclusive) or an
ISO datetime. Malformed -> 400; `start_date` after `end_date` -> 422. The date
field is `effective_date` (the business date the trial balance already uses).

## Methodology

* **Normal side.** ASSET and EXPENSE: debits - credits. LIABILITY, EQUITY,
  REVENUE: credits - debits. Customer Wallet (1001-1003) stays an ASSET, so a
  wallet statement runs `debit = money in`, `credit = money out`; 2001 mirrors
  the wallets as a liability (ADR-006).
* **Holder split.** Codes 1001-1003 hold both customer wallets and NovaPay's own
  cash (`SYS-1001`, ADR-006), so report lines carry `holder: CUSTOMER|NOVAPAY`.
* **Per currency.** Each currency balances on its own; the reports never add
  across currencies. Exposure is the one place INR equivalents appear.
* **Income statement.** Revenue = sum over REVENUE accounts, expenses = sum over
  EXPENSE accounts in the window, per currency; `net_profit = revenue - expenses`.
  Account membership comes from `account_catalog.account_type`; nothing is hardcoded.
  4020 (unrealised FX) is REVENUE / Non-Operating Income per ADR-007.
* **Balance sheet.** `Assets = Liabilities + Equity`. The ledger has no period-close
  entries, so revenue minus expense to date is shown as
  `current_earnings_unclosed` inside equity; `difference` must be `0.0000` for each
  currency and `balanced` reports it. Unposted (DRAFT) journals are excluded.
* **Statement.** Entries are ordered by `(effective_date, chain_position)`, a total
  order. `opening_balance` = normal-side balance of everything before `start_date`
  (0 if no start). Running balances are one window function over the whole range
  plus the opening balance, so **page N+1 starts exactly at page N's closing
  balance** (`page_opening_balance == previous page_closing_balance`);
  `closing_balance` is for the whole range, independent of the page.
* **Reversals / refunds / FX** need no special casing: they are ordinary posted
  entries (a reversal is a mirror journal; an FX conversion appears in both the
  source and target wallet statements).
* **Snapshots.** `POST /reports/snapshots` cuts at `ledger_chain_state.last_position`
  under REPEATABLE READ and stores per-account totals. `UNIQUE(chain_position)`
  prevents duplicates; concurrent callers get one snapshot and the rest receive it
  with `created:false`. Tables are append-only (UPDATE/DELETE trigger). A snapshot
  of position P is always verifiable: `verify` recomputes entries with
  `chain_position <= P` and reports differences without ever "fixing" anything.
  `balance_snapshots` (migration 009) remains the live cache used by the default
  trial balance and is reconciled against the ledger by `/trial-balance/reconciliation`.

## Examples

Statement page 2 of 4 (size 2):
```
GET /api/v1/accounts/2777/statement?page=2&page_size=2     X-User-Id: ADMIN:ops
{
  "opening_balance": "0.0000", "closing_balance": "5000.0000",
  "total_debits": "6020.0000", "total_credits": "1020.0000",
  "pagination": {"page": 2, "page_size": 2, "total_entries": 7, "total_pages": 4},
  "page_opening_balance": "4000.0000", "page_closing_balance": "4580.0000",
  "entries": [
    {"date": "2026-12-05T14:27:27.171144+00:00", "journal_id": "b1c5...", "transaction_type": "MERCHANT_PAYMENT_QR",
     "description": "Merchant payment: fee charged", "reference_id": null, "chain_position": 15885,
     "debit": null, "credit": "20.0000", "running_balance": "3980.0000"},
    {"date": "...", "transaction_type": "REFUND_PARTIAL", "reference_id": "b1c5...",
     "debit": "600.0000", "credit": null, "running_balance": "4580.0000"}]
}
```
Income statement (abridged): `{"currency":"INR","total_revenue":"136954.1528","total_expenses":"21366.3497","net_profit":"115587.8031","result":"PROFIT", "revenue":[{"account_code":"4001","holder":"NOVAPAY","balance":"57368.0000", ...}], ...}`

Balance sheet (abridged): `{"currency":"INR","total_assets":"9453797.3200","total_liabilities_and_equity":"9453797.3200","difference":"0.0000","balanced":true}`

Snapshot: `POST /reports/snapshots -> 201 {"snapshot_id":"...","chain_position":<head position>,"account_count":<n>,"created":true}`; repeat -> `200 {"created":false}`.

## CSV export

`GET /accounts/{id}/statement.csv[?start_date&end_date]` -> `text/csv; charset=utf-8`,
`Content-Disposition: attachment; filename="statement-{id}.csv"`, CRLF line endings.

Columns: `transaction_date, transaction_id, description, reference_id, debit, credit,
running_balance, currency`. `transaction_id` is the journal id. Debit/credit cells
are empty on the other side. Amounts keep four decimals. Quoting is done by Python's
`csv` writer (commas, quotes, newlines are RFC 4180 quoted). Text cells starting
with `=`, `+`, `-`, `@`, TAB or CR get a leading `'` to defuse spreadsheet formula
injection (the prefix is the only change to the value). Ranges above 100,000 rows
are rejected with 422 ("narrow the date range"); the file always covers the whole
requested range (no pagination).

## Known limitations

* No cross-currency P&L or balance sheet; consolidated INR figures would require a
  rate policy and are not produced. Exposure converts customer balances only, and a
  currency with a missing/stale rate is reported with `inr_equivalent: null` and
  excluded from the total.
* No period-close entries exist, so equity shows unclosed earnings instead of a
  closed Retained Earnings movement.
* Statement `OFFSET` pagination re-evaluates the window over the whole range per
  request (fine at current volumes; keyset pagination or the Stage 8 partitioning
  would help for very large accounts). Entries posted *between* page requests can
  shift later pages, as with any offset pagination.
* The date filter is `effective_date`, which can be back-dated by handlers that
  accept an effective date; the chain order (`chain_position`) is the tie-breaker.
* Snapshot lines are one row per account that has entries (~3,000 rows per snapshot
  on the test database); snapshots are append-only and cannot be deleted, so create
  them on a schedule, not per request.
* Trial balance, reconciliation and exposure remain unauthenticated (Stage 2/5
  behaviour) - protect them at the gateway.
* Customer statements trust `X-User-Id` (see docs/security.md).
