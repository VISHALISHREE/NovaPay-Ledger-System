# Database schema (as built)

Generated from the live schema of `novapay_test` after migrations 001–026 and 001a (27 files) were applied. **Migrations 027–034 (Phase 1) add tables and a partitioned `ledger_entries` that this diagram does not show yet**: see `docs/migrations.md` and ADR-009/010 (the diagram is regenerated with the final documentation pass)
(`information_schema.columns` and `pg_constraint`; the 36 monthly archive partitions
`ledger_entries_archive_YYYY_MM` for 2025-01..2027-12 are omitted from the diagram because they
share the columns of `ledger_entries_archive`). No hand-drawn content: if a column is missing here, it is
missing from the database. Source of truth for DDL: `migrations/`.

**Not drawn as arrows (by design, migration 017):** `balance_snapshot_lines.account_id`,
`balance_snapshot_sets` and the archive tables carry account/journal ids **without** foreign keys to
`financial_accounts`, because FK checks took `FOR KEY SHARE` locks that deadlocked with posting
(`docs/performance.md` defect 1).

**Important differences from the PDF's reference schema** (see `docs/submission-notes.md`): the live
`ledger_entries` table is a single ordinary table, **not** natively partitioned (ADR-003); `entry_id` is UUID v4;
there is no entry-level `status` column (the status lives on `journal_transactions`; since migration 021 the view `ledger_entries_with_status` derives POSTED/REVERSED per entry (PENDING is never produced) and is not drawn in the diagram; it is auto-updatable and insertable in PostgreSQL terms: UPDATE and DELETE through it are rejected only by the immutability triggers on `ledger_entries`, while INSERT is not blocked, exactly as for the table itself); `account_id` is BIGINT.

```mermaid
erDiagram
    account_catalog {
        bigint id "NOT NULL"
        varchar_10_ account_code "NOT NULL"
        varchar_100_ account_name "NOT NULL"
        varchar_20_ account_type "NOT NULL"
        varchar_50_ sub_type
        char_3_ currency "NOT NULL"
        timestamptz created_at "NOT NULL"
    }
    archive_cold_exports {
        uuid export_id "NOT NULL"
        uuid manifest_id "NOT NULL"
        text file_name "NOT NULL"
        char_64_ file_sha256 "NOT NULL"
        bigint row_count "NOT NULL"
        varchar_100_ exported_by "NOT NULL"
        timestamptz exported_at "NOT NULL"
    }
    archive_manifests {
        uuid manifest_id "NOT NULL"
        timestamptz period_start "NOT NULL"
        timestamptz period_end "NOT NULL"
        bigint row_count "NOT NULL"
        bigint min_chain_position
        bigint max_chain_position
        char_64_ first_entry_hash
        char_64_ last_entry_hash
        char_64_ content_digest "NOT NULL"
        varchar_100_ archived_by "NOT NULL"
        timestamptz archived_at "NOT NULL"
    }
    balance_snapshot_lines {
        uuid snapshot_id "NOT NULL"
        bigint account_id "NOT NULL"
        char_3_ currency "NOT NULL"
        numeric total_debits "NOT NULL"
        numeric total_credits "NOT NULL"
        bigint entry_count "NOT NULL"
    }
    balance_snapshot_sets {
        uuid snapshot_id "NOT NULL"
        bigint chain_position "NOT NULL"
        char_64_ chain_hash
        integer account_count "NOT NULL"
        varchar_100_ created_by "NOT NULL"
        timestamptz created_at "NOT NULL"
    }
    balance_snapshots {
        bigint account_id "NOT NULL"
        char_3_ currency "NOT NULL"
        numeric total_debits "NOT NULL"
        numeric total_credits "NOT NULL"
        bigint entry_count "NOT NULL"
        bigint last_chain_position "NOT NULL"
        timestamptz updated_at "NOT NULL"
    }
    billers {
        varchar_40_ biller_id "NOT NULL"
        varchar_100_ name "NOT NULL"
        varchar_12_ status "NOT NULL"
        numeric convenience_fee "NOT NULL"
        timestamptz created_at "NOT NULL"
    }
    campaigns {
        varchar_40_ code "NOT NULL"
        varchar_10_ kind "NOT NULL"
        varchar_12_ status "NOT NULL"
        char_3_ currency "NOT NULL"
        timestamptz starts_at "NOT NULL"
        timestamptz ends_at "NOT NULL"
        numeric fixed_amount
        numeric per_user_cap
        numeric campaign_cap
        timestamptz created_at "NOT NULL"
    }
    chain_gap_acknowledgements {
        uuid ack_id "NOT NULL"
        bigint gap_start "NOT NULL"
        bigint gap_end "NOT NULL"
        text reason "NOT NULL"
        jsonb evidence "NOT NULL"
        varchar_100_ acknowledged_by "NOT NULL"
        timestamptz acknowledged_at "NOT NULL"
    }
    exchange_rate_snapshots {
        uuid snapshot_id "NOT NULL"
        char_3_ base_currency "NOT NULL"
        char_3_ quote_currency "NOT NULL"
        numeric rate "NOT NULL"
        numeric inverse_rate "NOT NULL"
        varchar_50_ source "NOT NULL"
        timestamptz captured_at "NOT NULL"
        timestamptz valid_from "NOT NULL"
        timestamptz valid_until
        varchar_100_ created_by "NOT NULL"
        timestamptz created_at "NOT NULL"
    }
    financial_accounts {
        bigint id "NOT NULL"
        varchar_30_ account_number "NOT NULL"
        bigint catalog_id "NOT NULL"
        varchar_100_ owner_reference
        char_3_ currency "NOT NULL"
        varchar_20_ status "NOT NULL"
        timestamptz created_at "NOT NULL"
    }
    fx_conversions {
        uuid journal_id "NOT NULL"
        uuid snapshot_id "NOT NULL"
        bigint source_account_id "NOT NULL"
        bigint target_account_id "NOT NULL"
        char_3_ source_currency "NOT NULL"
        char_3_ target_currency "NOT NULL"
        numeric source_amount "NOT NULL"
        numeric gross_target_amount "NOT NULL"
        numeric markup_amount "NOT NULL"
        numeric net_target_amount "NOT NULL"
        numeric applied_rate "NOT NULL"
        numeric markup_rate "NOT NULL"
        varchar_20_ purpose_code "NOT NULL"
        varchar_100_ created_by "NOT NULL"
        timestamptz created_at "NOT NULL"
    }
    idempotency_keys {
        bigint id "NOT NULL"
        varchar_100_ user_id "NOT NULL"
        varchar_128_ idempotency_key "NOT NULL"
        integer generation "NOT NULL"
        varchar_100_ endpoint "NOT NULL"
        char_64_ request_hash "NOT NULL"
        varchar_12_ status "NOT NULL"
        integer response_status
        jsonb response_body
        varchar_10_ failure_class
        boolean failure_retryable
        boolean failure_class_backfilled "NOT NULL"

        uuid journal_id
        timestamptz created_at "NOT NULL"
        timestamptz updated_at "NOT NULL"
        timestamptz expires_at "NOT NULL"
    }
    journal_transactions {
        uuid journal_id "NOT NULL"
        varchar_50_ transaction_type "NOT NULL"
        varchar_255_ idempotency_key "NOT NULL"
        uuid reference_id
        text description
        varchar_100_ created_by "NOT NULL"
        varchar_20_ status "NOT NULL"
        timestamptz created_at "NOT NULL"
        timestamptz posted_at
        varchar_64_ request_id
        char_64_ request_hash
    }
    ledger_chain_state {
        integer id "NOT NULL"
        char_64_ last_hash
        bigint last_position "NOT NULL"
    }
    ledger_entries {
        uuid entry_id "NOT NULL"
        uuid journal_id "NOT NULL"
        bigint account_id "NOT NULL"
        varchar_10_ entry_type "NOT NULL"
        numeric amount "NOT NULL"
        char_3_ currency "NOT NULL"
        timestamptz effective_date "NOT NULL"
        timestamptz posted_at "NOT NULL"
        varchar_100_ created_by "NOT NULL"
        varchar_50_ reference_type
        uuid reference_id
        text narrative
        char_64_ hash
        char_64_ previous_hash
        jsonb metadata "NOT NULL"
        timestamptz created_at "NOT NULL"
        varchar_255_ idempotency_key "NOT NULL"
        bigint chain_position "NOT NULL"
    }
    ledger_entries_archive {
        uuid entry_id "NOT NULL"
        uuid journal_id "NOT NULL"
        bigint account_id "NOT NULL"
        varchar_10_ entry_type "NOT NULL"
        numeric amount "NOT NULL"
        char_3_ currency "NOT NULL"
        timestamptz effective_date "NOT NULL"
        timestamptz posted_at "NOT NULL"
        varchar_100_ created_by "NOT NULL"
        varchar_50_ reference_type
        uuid reference_id
        text narrative
        char_64_ hash
        char_64_ previous_hash
        jsonb metadata "NOT NULL"
        timestamptz created_at "NOT NULL"
        varchar_255_ idempotency_key "NOT NULL"
        bigint chain_position "NOT NULL"
        timestamptz archived_at "NOT NULL"
    }
    merchants {
        varchar_40_ merchant_id "NOT NULL"
        varchar_100_ name "NOT NULL"
        char_4_ mcc "NOT NULL"
        varchar_12_ status "NOT NULL"
        timestamptz created_at "NOT NULL"
    }
    reward_points_ledger {
        bigint id "NOT NULL"
        bigint account_id "NOT NULL"
        bigint points "NOT NULL"
        varchar_100_ reason "NOT NULL"
        uuid journal_id
        timestamptz created_at "NOT NULL"
    }
    schema_migrations {
        text filename "NOT NULL"
        char_64_ checksum "NOT NULL"
        timestamptz applied_at "NOT NULL"
        boolean baselined "NOT NULL"
    }
    system_checks {
        varchar_50_ check_name "NOT NULL"
        varchar_20_ status "NOT NULL"
        text detail
        timestamptz checked_at "NOT NULL"
    }
    job_runs {
        bigint id "NOT NULL"
        varchar_50_ job_name "NOT NULL"
        date run_date "NOT NULL"
        varchar_10_ status "NOT NULL"
        varchar_12_ mode "NOT NULL"
        integer attempts "NOT NULL"
        varchar_100_ claimed_by
        timestamptz started_at "NOT NULL"
        timestamptz heartbeat_at "NOT NULL"
        timestamptz finished_at
        timestamptz next_retry_at
        text error
        jsonb result
    }
    job_run_events {
        bigint id "NOT NULL"
        varchar_50_ job_name "NOT NULL"
        date run_date "NOT NULL"
        integer attempt "NOT NULL"
        varchar_20_ event_type "NOT NULL"
        varchar_100_ operator "NOT NULL"
        text reason
        varchar_10_ previous_status "NOT NULL"
        integer previous_attempts "NOT NULL"
        text previous_error
        timestamptz created_at "NOT NULL"
    }
    job_runs ||--o{ job_run_events : "job_name, run_date"
    archive_manifests ||--o{ archive_cold_exports : "manifest_id"
    balance_snapshot_sets ||--o{ balance_snapshot_lines : "snapshot_id"
    financial_accounts ||--o{ balance_snapshots : "account_id"
    account_catalog ||--o{ financial_accounts : "catalog_id"
    journal_transactions ||--o{ fx_conversions : "journal_id"
    exchange_rate_snapshots ||--o{ fx_conversions : "snapshot_id"
    financial_accounts ||--o{ fx_conversions : "source_account_id"
    financial_accounts ||--o{ fx_conversions : "target_account_id"
    journal_transactions ||--o{ idempotency_keys : "journal_id"
    financial_accounts ||--o{ ledger_entries : "account_id"
    journal_transactions ||--o{ ledger_entries : "journal_id"
    financial_accounts ||--o{ reward_points_ledger : "account_id"
    journal_transactions ||--o{ reward_points_ledger : "journal_id"
```

## Immutability triggers present in the schema
`prevent_ledger_update/delete` (ledger_entries), and equivalent update/delete guards on `exchange_rate_snapshots`,
`fx_conversions`, `balance_snapshot_sets`, `balance_snapshot_lines`, `ledger_entries_archive`,
`archive_manifests`, `archive_cold_exports`, `chain_gap_acknowledgements`.

## Key indexes on the hot tables
* `ledger_entries`: `ledger_entries_pkey(entry_id)`, `UNIQUE(chain_position)`, `UNIQUE(idempotency_key)`,
  `idx_ledger_account_effective_chain (account_id, effective_date, chain_position) INCLUDE (entry_type, amount, journal_id)`
  (migration 020), plus single-column indexes on `account_id`, `currency`, `effective_date`, `journal_id`, and a partial
  expression index on `metadata->>'customer_account_id'`.
* `journal_transactions`: PK `journal_id`, `UNIQUE(idempotency_key)`, partial unique
  `uq_one_posted_reversal_per_original` (one posted reversal per original, migration 006).
* `idempotency_keys`: `UNIQUE(user_id, idempotency_key)`, index on `expires_at`.

## How to regenerate
```sql
select table_name, column_name, data_type, is_nullable from information_schema.columns where table_schema='public';
select conrelid::regclass::text, pg_get_constraintdef(oid) from pg_constraint where contype='f';
```
