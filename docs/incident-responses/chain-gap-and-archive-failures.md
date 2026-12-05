# Incident response: chain-position gap, archive verification failure, lock/deadlock errors

General rule (all incidents): never UPDATE/DELETE ledger rows, never disable immutability triggers, never
TRUNCATE, never rewrite hashes, never drop a database or run `docker compose down -v`.

## A. `INVALID_CHAIN_POSITION` ("Expected position N, found M")

1. Is it a deletion or a benign gap? Run `python scripts/verify_hashes.py --json`. Look at the
   **BROKEN_HASH_LINK** errors:
   * `INVALID_CHAIN_POSITION` **and** `BROKEN_HASH_LINK` at the same position -> an entry is missing or was
     altered. Treat as a **security incident**; follow `ledger-integrity-failure.md`.
   * `INVALID_CHAIN_POSITION` only, hash link intact -> positions were skipped without any entry being removed
     (before migration 018 this happened when a transaction rolled back after inserting entries; after 018 it
     should not happen - if it does, that is a bug to report).
2. For the benign case only, record it (append-only, evidence is proven by the script):
   `python scripts/acknowledge_chain_gap.py --start N --end M --reason "<why>" --by <your admin id>`.
   The script refuses if entries exist in the range or if the entry after the gap does not link to the entry
   before it. Re-run verification; the gap appears under `acknowledged_gaps`.
3. Never close the gap by inserting or renumbering entries.

## B. `archive_partition.py verify|archive` fails (TXN_4301, DIGEST_MISMATCH, ROW_COUNT_MISMATCH, HASH_MISMATCH)

1. The hot table is authoritative and untouched. Run `scripts/verify_hashes.py` first: if the **hot** chain is
   VERIFIED the fault is in the archive copy.
2. Archive rows are append-only and cannot be edited. Do not try. Re-run `archive` (it re-copies a month whose
   copy failed verification; a verified month is returned idempotently). For a restored cold file, run
   `verify-file` before `restore`.
3. If hot verification also fails, switch to section A / `ledger-integrity-failure.md`.

## C. HTTP 500 or `DeadlockDetected` / `could not serialize access`

1. Find the request: the response carries `request_id`; the same id is stored on `journal_transactions.request_id`
   for transactions that committed (a rolled-back one leaves nothing in the ledger).
2. The ledger lock order is: customer/system accounts (sorted ids) -> `ledger_chain_state`. A handler that writes a
   row with a foreign key to `financial_accounts` (or to any account it did not lock) can deadlock with posting.
   Add the account to the handler's `extra_lock_ids` (see `RewardGrantHandler`) and add a regression test. Do not
   add FKs from derived/bulk tables to `financial_accounts` (migration 017 removed three for this reason).
3. A failed/rolled-back transaction must leave the ledger consistent: run `verify_hashes.py`, trial balance and
   reconciliation. Clients retry safely with the same `X-Idempotency-Key`.

## D. Health endpoint `degraded` or 503

`GET /api/v1/health` -> 503 means the database is unreachable (check the `db` container/network, credentials,
connection limits); `degraded` means the schema is incomplete (pending migrations or missing archive partitions).
Run `python scripts/migrate.py status` and `python scripts/manage_partitions.py status`.
