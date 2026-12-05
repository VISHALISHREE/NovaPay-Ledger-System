# API endpoint inventory

Extracted from the running application's route table (27 routes). Authentication: jwt mode requires `Authorization: Bearer` on everything except `/` and `/api/v1/health`; header mode
checks `X-User-Id` only where the "Access" column says so. `/` and `/api/v1/health` are public. "Admin" = `ADMIN*`/`SYSTEM*` actor (header mode)
or the admin/system role claim (jwt mode). Interactive docs (`/docs`) exist only when enabled.

| Method | Path | Purpose | Access (header mode, verified live) |
|---|---|---|---|
| GET | `/` | service banner | public |
| GET | `/api/v1/health` | DB latency, partitions, migrations, last verification (public, no secrets) | public |
| GET | `/api/v1/health/database` | DB connectivity check | OPEN |
| GET | `/api/v1/transaction-types` | registry of the 23 transaction types | OPEN |
| POST | `/api/v1/transactions` | post a transaction (`X-Idempotency-Key` required) | actor header required; handlers enforce per-type rules |
| GET | `/api/v1/transactions/{journal_id}` | journal with entries | OPEN (no owner check) |
| POST | `/api/v1/transactions/{journal_id}/reversal` | full reversal | actor header required; handler privilege rules |
| GET | `/api/v1/accounts/{account_id}/balance` | ledger-derived balance | OPEN (no owner check) |
| GET | `/api/v1/accounts/{account_id}/balance-history` | balance over time | owner or admin |
| GET | `/api/v1/accounts/{account_id}/statement` | paginated statement with running balance | owner or admin |
| GET | `/api/v1/accounts/{account_id}/statement.csv` | CSV export (row-capped) | owner or admin |
| GET | `/api/v1/trial-balance` | trial balance (per currency) | OPEN |
| GET | `/api/v1/trial-balance/reconciliation` | ledger vs snapshots reconciliation | OPEN (and writes a status row) |
| GET | `/api/v1/reports/account-balances` | balances by account | admin |
| GET | `/api/v1/reports/income-statement` | P&L | admin |
| GET | `/api/v1/reports/balance-sheet` | balance sheet | admin |
| GET | `/api/v1/reports/currency-exposure` | multi-currency exposure | OPEN |
| GET/POST | `/api/v1/reports/snapshots` | list / create immutable snapshot | admin |
| GET | `/api/v1/reports/snapshots/{snapshot_id}` | snapshot detail | admin |
| GET | `/api/v1/reports/snapshots/{snapshot_id}/verify` | snapshot vs ledger consistency | admin |
| GET | `/api/v1/fx/rates/current` | current FX rates | OPEN |
| POST | `/api/v1/fx/rates` | publish FX rate snapshot (admin) | admin |
| GET | `/api/v1/fx/rates/{snapshot_id}` | rate snapshot | OPEN |
| GET | `/api/v1/fx/conversions/{journal_id}` | conversion detail | OPEN |
| GET | `/api/v1/audit/verify` | hash-chain verification, optional date range (admin; 409 on failure) | admin |
| GET | `/api/v1/audit/anomalies` | 14 deterministic anomaly checks (admin) | admin |

Details: `docs/api/audit-api.md`, `docs/reporting.md`. Error envelope: `{error:{type,code,message,details,request_id,timestamp}}`.

**OPEN = no authorisation check in the code.** Verified with live requests: these return 200 to a caller with no
`X-User-Id` at all (header mode). In jwt mode any holder of a valid token can read them; there is no role or owner
check. Treat this as a release blocker for any exposure beyond a trusted network - see `docs/release/final-release-report.md`
(Known issues K1) and `docs/security.md`.
