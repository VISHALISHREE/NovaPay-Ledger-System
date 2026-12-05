# Security notes (Stage 6, extended in Stage 8)

## Authentication / authorisation

Two modes (`NOVAPAY_AUTH_MODE`), selected at start-up and validated by `validate_security_config`:

| Mode | How identity arrives | When to use |
|---|---|---|
| `header` (default) | caller-supplied `X-User-Id` is trusted | local development and tests only, **or** behind a gateway that authenticates users and overwrites/strips the header |
| `jwt` | `Authorization: Bearer <HS256 JWT>`; the service verifies it and *derives* `X-User-Id` from the `sub` claim; any client-supplied `X-User-Id` is discarded | direct exposure to an identity provider that issues HS256 tokens |

JWT rules (`app/auth.py`): algorithm pinned to HS256 (`none`/RS256 rejected), constant-time signature
compare, `exp`/`nbf` required and checked (leeway `NOVAPAY_JWT_LEEWAY_SECONDS`), `iss`/`aud` checked when
configured. Admin or system privilege comes **only** from the `roles` claim (`NOVAPAY_JWT_ADMIN_ROLE`,
`NOVAPAY_JWT_SYSTEM_ROLE`); a token whose `sub` merely starts with `ADMIN`/`SYSTEM` is rejected, so a user
cannot self-assign privilege through their id. Failures return 401 with `WWW-Authenticate: Bearer`.
`/` and `/api/v1/health` are public; everything else needs a token.

Production start-up refuses (the process exits) when: header mode without `NOVAPAY_TRUST_GATEWAY_HEADERS=true`;
a JWT secret shorter than 32 bytes; wildcard CORS. Interactive docs are off in production unless
`NOVAPAY_ENABLE_DOCS=true`. CORS is an explicit allow-list, no credentials.

**Required external dependency:** an identity provider / gateway that authenticates humans and services,
issues the tokens, manages key rotation and revocation, and terminates TLS. This service does not do login,
refresh, revocation or RS256/JWKS (stdlib-only decision; the dependency installs were unavailable on the build
host). Treat RS256/JWKS support as the first follow-up if your IdP cannot issue HS256 tokens.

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

## Deployment hardening (Stage 8)

* Compose publishes the database on `127.0.0.1` only (`DB_HOST_PORT`), and the API on loopback by default
  (`API_BIND`). Put a TLS-terminating gateway in front; do not publish the DB at all in production.
* The image runs as an unprivileged user (uid 10001) and has a `HEALTHCHECK` on `/api/v1/health`.
* `/api/v1/health` is public and exposes no secrets (DB latency, partition/migration summary, last
  reconciliation status). Unhandled errors return a generic envelope with a request id, never a stack trace.
* Secrets come from the environment / secret manager. `.env` is git-ignored; `.env.example` has placeholders.

## Outstanding production requirements (none of these are implemented or verified by this repository)

| Requirement | Status |
|---|---|
| External identity provider / gateway (login, token issuance, rotation, revocation) | NOT implemented - required |
| TLS termination | NOT implemented - required (service speaks plain HTTP) |
| Rate limiting / abuse protection | NOT implemented - gateway required |
| WAL archiving / point-in-time recovery | NOT configured; only logical `pg_dump` was drilled |
| Multi-instance API performance and pool tuning | NOT tested (single instance only) |
| Authorisation on the open read endpoints below | NOT implemented |
| Database password rotation (a dev default existed in early git history) | NOT done |

## Known limits (honest list)

* Header mode trusts `X-User-Id`; production must use `jwt` mode or an authenticating gateway.
* HS256 uses a shared secret: anyone holding it can mint tokens. Rotate it; prefer RS256/JWKS when available.
* No rate limiting, account lockout, token revocation list, or WAF in this service - gateway responsibilities.
* **Several read endpoints have no authorisation at all** (verified live, header mode, no header -> 200):
  `GET /trial-balance`, `GET /trial-balance/reconciliation` (also writes a `system_checks` row), `GET /transactions/{id}`,
  `GET /accounts/{id}/balance`, `GET /reports/currency-exposure`, `GET /fx/rates/*`, `GET /fx/conversions/*`,
  `GET /transaction-types`, `GET /health/database`. Statements, balance history, reports, snapshots, audit and FX-rate
  ingestion are protected (owner-or-admin / admin). In jwt mode these open reads still need a valid token but no role.
  Restrict them at the gateway or add checks before exposing the service beyond a trusted network.
* Not formally penetration-tested.
* No TLS in the service; no encryption at rest configured by this repository (database/volume level).
* `created_at` (used by the date filter) is not hashed; full verification does not depend on it.
* Audit log lines are not themselves tamper-evident.
* The hash chain proves tampering *after the fact*; it does not stop a database superuser from altering data
  and re-computing hashes. Keep DB credentials narrow and store periodic chain-head checkpoints off-system.
* This project has not been declared production-ready; see `docs/performance.md` and the final report for the
  evidence collected and what remains open.
