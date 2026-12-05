# API endpoint inventory and authorisation policy

28 routes, extracted from the running application's route table and enforced in code (`app/security.py`).
Identity: in `jwt` mode the actor is derived **only** from the verified token (`sub`; `ADMIN:<sub>`/`SYSTEM:<sub>` only
when the token has the configured admin/system role) and any client-supplied `X-User-Id` is discarded. In `header`
mode (development, or behind an authenticating gateway) the header is trusted - production refuses that mode unless
`NOVAPAY_TRUST_GATEWAY_HEADERS=true`. Denials: 401 unauthenticated, 403 forbidden; for foreign/missing **accounts**
non-admins get an identical 403, for foreign/missing **transactions** an identical 404 (no id probing).

Policy legend: PUBLIC = no auth; AUTH = any authenticated actor; ADMIN = ADMIN*/SYSTEM* actor (jwt: role claim);
OWNER|ADMIN = account owner (system accounts: admin only); PARTICIPANT|ADMIN = poster or owner of a customer account on
the journal.

| Method | Path | Policy | Purpose |
|---|---|---|---|
| GET | `/` | PUBLIC | service banner |
| GET | `/api/v1/health` | PUBLIC | liveness/readiness: DB up + latency, partition and migration summary, last reconciliation status (no secrets, no customer data) |
| GET | `/api/v1/health/database` | ADMIN | internal monitoring probe |
| GET | `/api/v1/transaction-types` | AUTH | registry of the 23 transaction types + payload schemas |
| POST | `/api/v1/transactions` | AUTH + per-type handler rules (owner/admin checks inside handlers; cross-customer withdrawals/transfers rejected) | post a transaction (`X-Idempotency-Key` required) |
| GET | `/api/v1/transactions/{journal_id}` | PARTICIPANT\|ADMIN | journal with entries |
| POST | `/api/v1/transactions/{journal_id}/reversal` | AUTH + handler rule (administrative actors only) | full reversal |
| GET | `/api/v1/accounts/{account_id}/balance` | OWNER\|ADMIN | ledger-derived balance |
| GET | `/api/v1/accounts/{account_id}/balance-history` | OWNER\|ADMIN | balance as of a date |
| GET | `/api/v1/accounts/{account_id}/statement` | OWNER\|ADMIN | paginated statement with running balance |
| GET | `/api/v1/accounts/{account_id}/statement.csv` | OWNER\|ADMIN | CSV export (row-capped) |
| GET | `/api/v1/trial-balance` | ADMIN | trial balance (per currency) |
| GET | `/api/v1/trial-balance/reconciliation` | ADMIN | reconciliation, **read-only** (writes nothing) |
| POST | `/api/v1/trial-balance/reconciliation/runs` | ADMIN | run reconciliation **and record** the outcome in `system_checks` (201) |
| GET | `/api/v1/reports/account-balances` | ADMIN | balances by account |
| GET | `/api/v1/reports/income-statement` | ADMIN | P&L |
| GET | `/api/v1/reports/balance-sheet` | ADMIN | balance sheet |
| GET | `/api/v1/reports/currency-exposure` | ADMIN | institution-wide multi-currency exposure |
| GET, POST | `/api/v1/reports/snapshots` | ADMIN | list / create immutable snapshot |
| GET | `/api/v1/reports/snapshots/{snapshot_id}` | ADMIN | snapshot detail |
| GET | `/api/v1/reports/snapshots/{snapshot_id}/verify` | ADMIN | snapshot vs ledger consistency |
| GET | `/api/v1/fx/rates/current` | AUTH | current FX rate (market data, no customer information) |
| GET | `/api/v1/fx/rates/{snapshot_id}` | AUTH | FX rate snapshot |
| POST | `/api/v1/fx/rates` | ADMIN | publish an FX rate snapshot |
| GET | `/api/v1/fx/conversions/{journal_id}` | PARTICIPANT\|ADMIN | conversion audit record |
| GET | `/api/v1/audit/verify` | ADMIN | hash-chain verification (409 on failure) |
| GET | `/api/v1/audit/anomalies` | ADMIN | 14 anomaly checks |

**GET requests never write** (proved by `tests/test_authorization_release.py::test_get_requests_do_not_modify_the_database`,
which compares every table's row count, `system_checks` and the chain head across repeated GETs).
Details: `docs/api/audit-api.md`, `docs/reporting.md`. Error envelope: `{error:{type,code,message,details,request_id,timestamp}}`.

Known residual behaviours: a transaction participant sees the whole journal, including the counterparty and system legs
(inherent to showing a double-entry journal); any authenticated caller can post a *deposit* into another customer's wallet
(KYC/AML flags are caller-supplied payload fields in this simulation); `GET /health` is public by design (Docker
healthcheck) and reveals migration/partition counts.
