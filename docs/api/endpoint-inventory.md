# API endpoint inventory and authorisation policy

58 routes (28 original + 30 added in Phase 1, marked **P1** below), extracted from the running application's route table and enforced in code (`app/security.py`).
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
| GET | `/api/v1/audit/anomalies` | ADMIN | 14 anomaly checks (+ opt-in heuristics: large round amount, after-hours, unusual account activity) |
| GET | `/api/v1/transactions/{journal_id}/lifecycle` | PARTICIPANT\|ADMIN | **P1** persisted lifecycle history (A4.1) |
| GET | `/api/v1/reports/reversal-summary` | ADMIN | **P1** reversals with reasons, gross vs net volume (A6.3) |
| POST | `/api/v1/reports/reconciliation/external` | ADMIN | **P1** reconcile an external bank/gateway statement with the ledger (A6.3); read-only unless `record` |
| GET, PUT | `/api/v1/admin/mode` | ADMIN | **P1** runtime mode NORMAL / READ_ONLY (A10.5) |
| GET | `/api/v1/admin/metrics` | ADMIN | **P1** latency p50/p95/p99, success rate by type, trial-balance and hash-chain status (A10.3) |
| GET | `/api/v1/admin/dependencies` | ADMIN | **P1** circuit-breaker state of gateway, bank, FX provider |
| GET, POST | `/api/v1/admin/alerts`, `/api/v1/admin/alerts/{id}/acknowledge` | ADMIN | **P1** operations alerts |
| GET, POST | `/api/v1/admin/queues`, `/api/v1/admin/queues/run` | ADMIN | **P1** payment retry queue; run due entries (blocked in read-only mode) |
| GET, POST | `/api/v1/admin/dead-letters`, `/api/v1/admin/dead-letters/{id}/resolve` | ADMIN | **P1** dead-letter queue; requeue or discard |
| GET, POST | `/api/v1/admin/quarantine`, `.../quarantine/scan`, `.../quarantine/{position}/release` | ADMIN | **P1** hash-chain quarantine list / scan / release |
| GET | `/api/v1/loans/{loan_id}` | OWNER\|ADMIN (borrower) | **P1** loan account view (scenario 3); others get 404 |
| POST | `/api/v1/account-closures` | AUTH (own accounts) \| ADMIN (any owner) | **P1** start a closure (scenario 4) |
| POST, GET | `/api/v1/account-closures/{id}/advance`, `.../{id}`, `.../{id}/statement` | OWNER\|ADMIN | **P1** advance / view / final statement; others get 404 |
| POST | `/api/v1/account-closures/{id}/cancel` | ADMIN | **P1** cancel an open closure |
| POST, GET | `/api/v1/pending-refunds`, `.../{id}`, `.../{id}/settle`, `.../{id}/cancel` | ADMIN | **P1** pending merchant refunds |
| PUT | `/api/v1/customers/{owner}/profile` | ADMIN | **P1** KYC status / tier |
| GET | `/api/v1/customers/{owner}/profile`, `.../lrs` | OWNER\|ADMIN | **P1** profile; LRS utilisation counter |
| GET | `/api/v1/remittances/{journal_id}/receipt` | PARTICIPANT\|ADMIN | **P1** FEMA remittance receipt |
| POST, GET | `/api/v1/settlements/runs`, `.../runs/{id}`, `.../runs/{id}/report.csv` | ADMIN | **P1** end-of-day merchant settlement run and report (scenario 1) |
| POST | `/api/v1/reports/reconciliation/upi` | ADMIN | **P2** NPCI/UPI-style settlement-file reconciliation (Part C 1.4); read-only, never posts |
| GET | `/api/v1/audit/export?from_date&to_date` | ADMIN | **P2** complete tamper-evident ledger export for a period, optionally HMAC-signed; verified offline by `scripts/ledger_export.py verify` (Part C 3.4/5.5) |
| GET, POST | `/api/v1/admin/refund-breaker`, `.../refund-breaker/reset` | ADMIN | **P2** refund-ratio circuit breaker state / operator reset (Part C 4.4) |
| GET, POST | `/api/v1/admin/liquidity`, `.../liquidity/check` | ADMIN | **P2** liquidity position, run-on-deposits early warning (Part C 5.1/5.4) |
| GET, POST | `/api/v1/admin/fx-monitor`, `.../fx-monitor/run` | ADMIN | **P2** FX rounding-residue and liability-drift monitor (Part C 2.3/2.4) |
| POST, GET | `/api/v1/confirmations`, `.../{id}`, `.../{id}/reviews` | ADMIN (submitter != reviewer) | **P2** signed third-party balance confirmations with maker-checker (Part C 3.2); never posts to the ledger |

Phase 1 also adds responses to the transaction endpoints: **202** `QUEUED` (payment gateway down), **429** `RATE_LIMITED` (`Retry-After`), **503** (dependency unavailable or
read-only mode). The authorisation matrix for the new endpoints is tested in the same test files as their behaviour (403 for a non-admin, 404 for a stranger).

**GET requests never write** (proved by `tests/test_authorization_release.py::test_get_requests_do_not_modify_the_database`,
which compares every table's row count, `system_checks` and the chain head across repeated GETs).
Details: `docs/api/audit-api.md`, `docs/reporting.md`. Error envelope: `{error:{type,code,message,details,request_id,timestamp}}`.

Known residual behaviours: a transaction participant sees the whole journal, including the counterparty and system legs
(inherent to showing a double-entry journal); any authenticated caller can post a *deposit* into another customer's wallet
(KYC/AML flags are caller-supplied payload fields in this simulation); `GET /health` is public by design (Docker
healthcheck) and reveals migration/partition counts.
