# Common Mistakes Catalogue: how each anti-pattern is handled (PDF pp.42-44)

Status: AVOIDED = the anti-pattern is not present and a test or constraint enforces that; PARTIAL = the risk is reduced but the
catalogue's "correct approach" is not followed literally. Nothing here is claimed beyond what the cited files show.

| # | Anti-pattern | Status | How it is handled (evidence) |
|---|---|---|---|
| 1 | FLOAT/DOUBLE for money | AVOIDED | `NUMERIC(19,4)` for every amount column (`migrations/002`, `009`); Python uses `Decimal`; request payloads reject floats (`src/validators/payloads.py::reject_float`, `Amount`) |
| 2 | Wallet balance as a mutable column | AVOIDED | Balances are derived from `SUM` of immutable entries (`src/services/balance_service.py`); `balance_snapshots` (`migrations/009`) is a read cache that is never the source of truth |
| 3 | Updating/deleting ledger entries | AVOIDED | `prevent_ledger_mutation()` triggers (`migrations/003`), SHA-256 hash chain (`src/utils/hash_chain.py`), corrections are reversal/refund journals (`reversal_service.py`, `refund_service.py`); tests `test_ledger_immutability_p1.py`, `test_audit_service.py` |
| 4 | Single-entry bookkeeping | AVOIDED | `ledger_service.validate_entries` requires matched debits/credits per currency before commit (`tests/unit/test_ledger_service.py`); `UNBALANCED_JOURNAL` anomaly check; `scripts/trial_balance.py` |
| 5 | No DB transaction for multi-line entries; use SAVEPOINTs | PARTIAL | Every journal is posted in one database transaction (all-or-nothing; `test_failed_hash_generation_rolls_back_journal`). **SAVEPOINTs are not used**: there is no nested operation inside a posting that needs partial rollback, so none was added |
| 6 | Check-then-act without locking | AVOIDED | `SELECT ... FOR UPDATE` on accounts in sorted order and on the chain head (`ledger_service.py`, `account_service.py`; ADR-002); tests `test_concurrent_withdrawals_cannot_overdraw`, `test_50_concurrent_withdrawals_exactly_20_succeed`, `test_concurrent_p2p_both_directions_no_deadlock` |
| 7 | Hard-coded exchange rates | AVOIDED | `exchange_rate_snapshots` with validity windows; expired rates are rejected (`fx_service.py`, `migrations/011`; `test_fx.py`) |
| 8 | Timezone-naive timestamps | AVOIDED | `TIMESTAMPTZ` columns stored in UTC (`migrations/002`); scheduled jobs are UTC; business-hours heuristics convert with an explicit timezone setting |
| 9 | Sequential integer IDs exposed | PARTIAL | Journal, entry and snapshot IDs are UUID v7 for new rows (`migrations/027`). **Account IDs remain BIGINT and appear in URLs** (`/accounts/{account_id}/...`) because every foreign key and the hash-chain inputs use them; access to an account requires ownership or an admin actor (`tests/integration/test_authorization_release.py`), which limits enumeration risk but does not remove the predictable identifier. Historical v4 ids are kept because they are part of the hash chain |
| 10 | No idempotency enforcement | AVOIDED | `UNIQUE` on `ledger_entries.idempotency_key` (`migrations/005`) and a dedicated `idempotency_keys` table written with an atomic `INSERT ... ON CONFLICT` (`src/services/transaction_executor.py`); request-hash conflict returns 409; tests `test_idempotency_p1.py`, `test_concurrent_duplicate_requests_post_exactly_once` |
| 11 | Business logic mixed with DB queries | PARTIAL | Routes (`src/routes/`) are thin and call a service layer (`src/services/`), and the database session is injected with FastAPI `Depends(get_db)` so tests can substitute it. **There is no separate repository/data-access layer**: services contain their own SQLAlchemy and SQL statements |
| 12 | Not testing with concurrent users | AVOIDED | k6 scripts `tests/load/concurrent-withdrawal.js`, `concurrent-p2p.js`, `migration-during-load.js`; thread-based tests `tests/load/test_stress_stage8.py`; results in `docs/performance.md` |

The three PARTIAL items (#5 no SAVEPOINT, #9 BIGINT account ids, #11 no repository layer) are also listed
in `docs/submission-notes.md` and `docs/compliance/final-matrix.md`.
