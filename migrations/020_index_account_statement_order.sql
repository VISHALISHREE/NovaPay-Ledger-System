-- migrate: no-transaction
-- 020: covering index for per-account statements / balances.
--
-- Statement and balance queries filter by account_id and order by
-- (effective_date, chain_position); the existing single-column idx_ledger_account_id forces a sort
-- (and heap fetches) over every entry of the account. This index delivers rows already ordered and
-- carries the columns the aggregates need, enabling index-only scans.
--
-- ONLINE: CREATE INDEX CONCURRENTLY does not block reads or writes (it waits for older transactions,
-- scans twice, and is slower than a plain build). It cannot run inside a transaction, hence the marker.
-- If a concurrent build is interrupted it leaves an INVALID index; drop it and re-run:
--   SELECT indexrelid::regclass FROM pg_index WHERE NOT indisvalid;
--   DROP INDEX CONCURRENTLY idx_ledger_account_effective_chain;
--
-- Cost: extra write amplification and disk on the ledger (measured in docs/performance.md).
-- Rollback (safe, performance only): DROP INDEX CONCURRENTLY idx_ledger_account_effective_chain;

SET lock_timeout = '5s';
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_ledger_account_effective_chain
    ON ledger_entries (account_id, effective_date, chain_position)
    INCLUDE (entry_type, amount, journal_id);
