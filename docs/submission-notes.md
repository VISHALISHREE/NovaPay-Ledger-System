# Submission notes: deliberate errors and design decisions

Running list (the specification states Part A / Part C contain deliberate errors).

| # | Where | Issue | Our handling |
|---|-------|-------|--------------|
| 1 | A4.2 type 4 | "Debit Wallet A / Credit Wallet B" inverts an ASSET wallet | Credit sender, debit recipient (ADR-006) |
| 2 | A5.1 | Fee revenue shown as a debit | Revenue credited via 4-line pattern (ADR-006) |
| 3 | A6.1 | Trial-balance query references `accounts` and `ledger_entries.status`; neither exists in our schema, and raw net_balance ignores account type | Status comes from `journal_transactions`; balances use each account's normal side (Stage 2) |
| 4 | A7.2 | Partitioned DDL uses `account_id UUID` | `financial_accounts.id` is BIGINT (existing FKs) |
| 5 | A9.1 | Partial unique index with `NOW()` | Not valid PostgreSQL; generation rotation (ADR-005) |
| 6 | A3.2 | Five-line FX example does not balance as printed (and omits the customer liability) | Eight-line, per-currency balanced pattern plus a 4003 markup line (Stage 5, `services/transactions/fx.py`); revaluation to 4020 per ADR-007 |
