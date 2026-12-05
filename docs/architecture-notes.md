# Architecture notes

Superseded by `docs/architecture/overview.md` and the ADRs in `docs/architecture/`. The original initial decisions
(PostgreSQL as system of record, NUMERIC money, append-only ledger with reversals, balanced journals, atomic
commit, idempotency before breadth) all still hold and are now enforced as described there.
