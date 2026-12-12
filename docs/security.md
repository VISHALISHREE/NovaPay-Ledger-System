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
| Rate limiting / abuse protection | HTTP 429 token bucket per identity (in-process, per worker; Phase 1). A gateway is still needed for distributed limits, WAF and DDoS protection |
| WAL archiving / point-in-time recovery | NOT configured; only logical `pg_dump` was drilled |
| Multi-instance API performance and pool tuning | NOT tested (single instance only) |
| Authorisation on every endpoint | IMPLEMENTED and tested (previously open reads fixed); depends on the IdP issuing `sub` = owner reference |
| Database password rotation and history cleanup | DONE for the compose database (`docs/credential-rotation.md`, `docs/release/git-history-cleanup.md`); rotate again in any real environment and use a secret manager |

## Known limits (honest list)

* Header mode trusts `X-User-Id`; production must use `jwt` mode or an authenticating gateway.
* HS256 uses a shared secret: anyone holding it can mint tokens. Rotate it; prefer RS256/JWKS when available.
* No account lockout, token revocation list or WAF in this service - gateway responsibilities. Rate limiting exists only as an in-process per-worker token bucket (see the rate-limiting entry below).
* Authorisation is enforced server-side on every route (`app/security.py`, table in `docs/api/endpoint-inventory.md`):
  admin-only for institution-wide data (trial balance, reconciliation, reports, exposure, audit, DB health), owner-or-admin
  for accounts, participant-or-admin for transactions and FX conversions, any authenticated actor for market FX rates and
  the transaction-type registry. Verified by 34 authorisation tests (header and JWT mode), mutation checks, and live HTTP
  runs against the deployed container and a live JWT-mode server.
* **Ownership is matched by string equality** between the authenticated identity (`sub` in jwt mode) and
  `financial_accounts.owner_reference`. Your identity provider must issue `sub` values that equal the owner references
  used when accounts are created; otherwise customers will be denied (fail-closed) or, if references collide, shared.
* A transaction participant sees the whole journal (counterparty and system legs). Any authenticated caller can post a
  *deposit* into another customer's wallet (KYC/AML flags are caller-supplied payload fields in this simulation); withdrawals
  and transfers from another customer's wallet are rejected.
* `GET /api/v1/health` is public by design (container healthcheck) and reveals DB latency, partition and migration counts and
  the last reconciliation status.
* The application connects as the database owner role (a superuser in the compose setup). A least-privilege application role
  is recommended for production and not implemented.
* Not formally penetration-tested.
* No TLS in the service; no encryption at rest configured by this repository (database/volume level).
* `created_at` (used by the date filter) is not hashed; full verification does not depend on it.
* Audit log lines are not themselves tamper-evident.
* The hash chain proves tampering *after the fact*; it does not stop a database superuser from altering data
  and re-computing hashes. Keep DB credentials narrow and store periodic chain-head checkpoints off-system.
* This project has not been declared production-ready; see `docs/performance.md` and the final report for the
  evidence collected and what remains open.

## Phase 1 additions (resilience and abuse controls)

* **Rate limiting (A10.1):** HTTP 429 `RATE_LIMITED` / `TXN_4290` with `Retry-After`; per-identity token bucket (`NOVAPAY_RATE_LIMIT_PER_MINUTE`, default 3000, burst 500; `0` disables). The limit is per API process; keep a gateway limiter in front of the service. `/api/v1/health` is never limited.
* **Read-only mode (A10.5):** `PUT /api/v1/admin/mode {"mode": "READ_ONLY"}` (or `NOVAPAY_READ_ONLY=true`) makes every state-changing call outside `/admin` return 503 `TXN_5031` with `Retry-After`; balances, statements and reports keep working.
* **Admin surface:** `/api/v1/admin/*` (mode, metrics, alerts, queues, dead letters, quarantine) is ADMIN-only; the endpoint inventory lists each policy.
* **Hash-chain quarantine:** a failed entry is recorded in `quarantined_entries` and raises a CRITICAL alert; processing continues (ADR-010). The immutable row is never modified.
* **Closed accounts:** a database trigger refuses ledger entries on a `CLOSED` account in addition to the handler checks.
* **Remittances:** the LRS/TCS counters and the FEMA receipt are append-only (UPDATE/DELETE rejected by trigger).
* Known limits unchanged: authentication still needs an external identity provider; TLS and network controls are the platform's job.
