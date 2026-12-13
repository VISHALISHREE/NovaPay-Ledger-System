# Architecture overview (final)

PostgreSQL 16 is the system of record; a FastAPI service (Python 3.12, SQLAlchemy 2, Decimal for all money)
exposes `/api/v1`. Everything financial is derived from one append-only table.

```
client / gateway -> [AuthMiddleware: header | jwt] -> routes -> executor -> handler.build()
                                                                    |              |
                                                       idempotency (ADR-005)   balanced entries
                                                                    |______________|
                                                                           |
                                                                           v
                              ledger_service.post_transaction   (one DB transaction)
                                1. lock accounts (sorted ids + handler extra lock ids)
                                2. lock ledger_chain_state row (FOR UPDATE)   <- single serialisation point
                                3. insert journal + entries; position = last_position + 1;
                                   hash = SHA-256(prev, data)
                                4. handler.finalize (derived rows)
                                5. commit
```

## Invariants and where they are enforced
| Invariant | Enforcement |
|---|---|
| Entries never change | DB triggers `prevent_ledger_update/delete` (never disabled; tests prove they survive restore) |
| Tamper evidence | per-entry SHA-256 hash chain, global total order via `chain_position`; `verify_chain`, `scripts/verify_hashes.py` |
| No gaps | positions allocated under the chain lock (migration 018); historical gaps only via append-only acknowledgement with proven hash link |
| Journals balance | per-currency check before commit; trial balance / anomaly checks after |
| Idempotent requests | per-user keys + ledger-level `UNIQUE(idempotency_key)` |
| No double reversal/refund | unique partial index (006), refund/reversal guards |
| Wallets are ASSETS | ADR-006; 2001 liability mirrors customer wallets (checked after every stress run) |
| Lock order | accounts then chain row; derived tables have no FK to `financial_accounts` (017) |

## Components
`app/auth.py` identity (header or HS256 JWT) - `app/routes/*` HTTP - `app/services/transactions/*` 23 handlers
(20 specified + grant, reversal, FX revaluation) - `ledger_service` posting/hash chain - `audit_service`,
`anomaly_service` (16 checks) - `report_service`, `trial_balance_service`, `snapshot_service` - `archive_service`
(warm partitions, cold export) - `routes/health.py`.
Scripts: `migrate.py`, `verify_hashes.py`, `manage_partitions.py`, `archive_partition.py`,
`acknowledge_chain_gap.py`, `benchmark_stage8.py`, `load_during_event.py`.

## Data tiers
Hot `ledger_entries` (authority) -> verified monthly-partitioned copy `ledger_entries_archive` -> gzip CSV cold exports.
Rationale and the decision not to partition the hot table: ADR-003. Other decisions: ADR-005 idempotency,
ADR-006 wallet model, ADR-007 unrealised FX.

## Deployment shape
`db` (postgres:16, loopback, 256 MB shm) -> `migrate` (up --seed) -> `api` (non-root, healthcheck). A TLS-terminating
gateway and an identity provider are external dependencies (docs/security.md).
