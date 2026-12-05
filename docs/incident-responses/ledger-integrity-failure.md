# Incident response: ledger hash-chain / audit failure

Trigger: `GET /audit/verify` returns 409, `scripts/verify_hashes.py` exits 1, or
`/audit/anomalies` reports CRITICAL findings.

1. **Do not "fix" the data.** Never UPDATE/DELETE ledger rows, disable the
   immutability triggers, TRUNCATE, or rewrite hashes. The stored chain is the
   evidence.
2. **Preserve evidence.** Run `python scripts/verify_hashes.py --json > report.json`
   and save `/audit/anomalies` output; take a `pg_dump` of the database
   (read-only) to a secure location.
3. **Triage by error type** (positions are exact):
   - `HASH_MISMATCH` at N + `BROKEN_HASH_LINK` at N+1: entry N content changed.
   - `INVALID_CHAIN_POSITION` + `BROKEN_HASH_LINK`: an entry is missing.
   - `CHAIN_POSITION_MISMATCH` / `CHAIN_HEAD_MISMATCH` only: chain-state record
     out of step with the ledger (often an interrupted manual intervention).
   - Findings such as `UNBALANCED_JOURNAL`: a journal was created outside the
     application path.
4. **Contain.** Stop writers (scale the API to zero or block `POST /transactions`
   at the gateway) while investigating; reads are safe.
5. **Locate the cause.** Compare with the last good backup or WAL point-in-time
   restore into a *separate* database; check DB audit logs for who held
   superuser/owner access; review the `novapay.audit` request log around the
   time of the first failed position's `created_at`.
6. **Recover.** Restore from the last verified backup into a new database and
   replay later valid transactions from the application's idempotent request
   records; never repair in place. Corrections to business state are made with
   new reversing journals, not edits.
7. **Close out.** Re-run full verification (`exit 0`), the trial balance and
   reconciliation, record timeline and root cause, and rotate DB credentials if
   unauthorised access is suspected.

Scheduled check: run `verify_hashes.py` nightly and alert on a non-zero exit.
