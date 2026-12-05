# Security notes (Stage 6)

## Authentication / authorisation
The platform's existing actor model is used: every call carries `X-User-Id`;
actors whose id starts with `ADMIN` or `SYSTEM` (`PRIVILEGED_ACTOR_PREFIXES`)
are administrative. This is **not** a production identity system - the header
is trusted. Deploy behind an API gateway that authenticates callers and sets
`X-User-Id` itself; never expose the service directly.

| Endpoint | No header | Non-admin | Admin |
|----------|-----------|-----------|-------|
| `GET /api/v1/audit/verify` | 401 | 403 | 200 / 409 |
| `GET /api/v1/audit/anomalies` | 401 | 403 | 200 |

## Audit activity log - what is and is not recorded
Recorded: request id, method, **route template**, status, duration, UTC
timestamp, sanitised actor id (`[A-Za-z0-9_.:@-]`, max 64 chars, so a crafted
header cannot inject log lines).
Never recorded: request/response bodies, query strings, `Authorization`,
`Cookie` or any other header, idempotency keys, client IP, URL path values
(only the template), `DATABASE_URL` or any environment variable.
Tests (`test_audit_stage6.py`) assert that passwords, bearer tokens, cookies,
query secrets, card numbers, idempotency keys and database credentials never
appear in the log.

## Database access
- The CLI runs in `SET TRANSACTION READ ONLY` and never commits; it never prints
  `DATABASE_URL`; connection failures print only the exception class.
- Connections fail fast (`NOVAPAY_DB_CONNECT_TIMEOUT`, default 10 s).
- Immutability triggers on `ledger_entries` are never disabled; tests that
  simulate tampering use detached copies or transactions that are rolled back,
  and raw test inserts use explicit chain positions so the identity sequence is
  never consumed.
- Credentials live only in `.env` (git-ignored); `.env.example` has placeholders.

## Known limits
- `X-User-Id` is trusted (see above).
- `created_at` (used by the date filter) is not hashed; full verification does
  not depend on it.
- Audit log lines are not themselves tamper-evident.
