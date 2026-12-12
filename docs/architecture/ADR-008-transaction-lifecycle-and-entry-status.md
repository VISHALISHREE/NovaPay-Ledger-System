# ADR-008: Transaction lifecycle, entry-level status, scheduling and recorded deviations

**Status:** Accepted (design approved in P1 Step 2). Implementation proceeds in stages; each section below says
whether it is **implemented**, **planned (stage N)** or **documented deviation**. Nothing in this ADR is claimed
as implemented unless marked so.

## Context
Spec A4.1 lists the lifecycle INITIATED, PROCESSING, POSTED, FAILED, REJECTED, REVERSAL_PENDING, REVERSED.
Spec A2.3 gives `ledger_entries.status` as PENDING/POSTED/REVERSED ("once POSTED, only REVERSED is allowed").
Ledger entries are immutable (triggers `prevent_ledger_update` / `prevent_ledger_delete`) and hash-chained, so a
mutable status column on `ledger_entries` is incompatible with the design.

Facts about the current code (verified by reading it, and by read-only queries on `novapay_test` before this ADR):
* `journal_transactions.status` is `DRAFT | POSTED | REVERSED` (check constraint, migration 019). `post_transaction`
  inserts DRAFT and sets POSTED inside one database transaction. All 36,984 journals in `novapay_test` are POSTED.
* No code sets a journal to REVERSED. A reversal is a separate `REVERSAL` journal whose `reference_id` is the original,
  guarded by the unique partial index `uq_one_posted_reversal_per_original`. `is_reversed()` already derives
  "reversed" from that link.
* A failed request leaves no journal. Its outcome exists only in `idempotency_keys.status` (PROCESSING / COMPLETED / FAILED).
* The hash input contains `journal_id, account_id, entry_type, amount, currency, effective_date, created_by,
  reference_type, reference_id, narrative, metadata, idempotency_key` and the previous hash. It contains no status and no
  chain position, so a derived status can never affect a hash.

## Decision 1: lifecycle states and where each lives
| PDF state | Persisted where | Status |
|---|---|---|
| INITIATED | Implicit: the request is accepted and the idempotency row is inserted | Documented only |
| PROCESSING | `idempotency_keys.status = 'PROCESSING'` while the request runs. No journal exists yet | Implemented (pre-existing) |
| POSTED | `journal_transactions.status = 'POSTED'` and entries exist | Implemented (pre-existing) |
| FAILED | `idempotency_keys.status = 'FAILED'` with `failure_class = 'FAILED'` | **Implemented (Stage 3, migration 022)** |
| REJECTED | `idempotency_keys.status = 'FAILED'` with `failure_class = 'REJECTED'` | **Implemented (Stage 3, migration 022)** |
| REVERSED | **Derived**: a POSTED `REVERSAL` journal references the original. The original row is never updated | View planned (Stage 2) |
| REVERSAL_PENDING | **Not applicable.** Reversals post immediately in one step; there is no approval workflow. A maker-checker flow was explicitly declined | Documented deviation |

`journal_transactions.status = 'DRAFT'` exists only inside the posting transaction and is never observable by another
session. `journal_transactions.status = 'REVERSED'` stays permitted by the check constraint (migration 019, which we do not
change) but **is never written**; REVERSED is always derived, so historical and new journals follow one rule.

### Transition table
Allowed transitions (anything else is forbidden and must be impossible through the application):

| From | To | Trigger | Persisted change |
|---|---|---|---|
| (none) | PROCESSING | accepted request with a new or expired key | insert `idempotency_keys` row |
| PROCESSING | POSTED | handler succeeds | journal DRAFT→POSTED, entries inserted, key COMPLETED, all or nothing |
| PROCESSING | REJECTED | `ApiError` with a 4xx business/validation/authorization outcome after the key is acquired | key FAILED, `failure_class=REJECTED` |
| PROCESSING | FAILED | `ApiError` with 5xx, or an unexpected exception that is still recorded | key FAILED, `failure_class=FAILED` |
| PROCESSING | (rolled back) | process dies or an unexpected exception rolls back the bookkeeping session | no key row remains (current behaviour, see Decision 5) |
| FAILED / REJECTED | PROCESSING | retry with the same key and same body | key row re-acquired |
| POSTED | REVERSED (derived) | a POSTED `REVERSAL` journal referencing it is committed | nothing changes on the original |
| REVERSED | anything | forbidden | `uq_one_posted_reversal_per_original`, "a reversal cannot be reversed" |
| POSTED | FAILED, REJECTED, PROCESSING | forbidden | no code path |

Schema/payload validation errors raised before the key is acquired do not create a key row and so have no lifecycle state.

### Failure classification rules (defined first, implemented and tested in Stage 3)
* **REJECTED**: the system understood the request and refused it by rule: an `ApiError` with HTTP status 400–499 that is **not retryable**
  (validation, authorization, not found, insufficient balance, limit exceeded, already reversed, idempotency-key reuse with a different body).
* **FAILED**: the system could not complete a valid request: HTTP 500–599, and any **retryable** `ApiError`, including a transient 4xx.
* **Retryability is separate metadata** (Stage 4, migration 023): `ApiError.retryable` (default `False`, never serialised into the error body) is
  set only by `retryable_conflict()` (409 `TXN_4091`, "state changed while processing; retry") and `service_unavailable()` (503). The executor stores it in
  `idempotency_keys.failure_retryable` (`FALSE` for ordinary refusals, NULL when not failed or unknown). HTTP status codes and error bodies are unchanged.
* Unexpected exceptions that roll back the bookkeeping session leave no key row, so they have no class.
* `failure_class` is NULL unless `status = 'FAILED'`. Allowed values: `REJECTED`, `FAILED`. Check constraints enforce both (`idempotency_keys_failure_class_check`), and a retried or completed key has the class cleared by the application (a stale class would violate the constraint).
* `failure_class_backfilled` (added by migration 022) is TRUE only for rows classified by the migration from `response_status`; rows with no stored status stay NULL. Rows written by the application are never marked backfilled.
* Additive API field: every journal response (POST, replay and `GET /transactions/{id}`) carries `lifecycle_state` (`POSTED` or `REVERSED`). It is derived at read time with the same predicate as the Stage 2 view. `status` is unchanged (the original journal stays `POSTED`). A replayed idempotent response is the stored snapshot of the original reply, so it keeps the state it had then; use GET for the live state. There is no endpoint that exposes a failed key's class yet; it is persisted for operations and later reporting.
* Superseded edge (Stage 3 note): the first version classed every 4xx REJECTED, including the transient 409 `TXN_4091`. Stage 4 corrects this; migration 023 re-labelled the 9 backfilled `TXN_4091` rows in `novapay_test` as FAILED + retryable from their stored error code (still evidence, still flagged `failure_class_backfilled`). A 409 `IDEMPOTENCY_CONFLICT` (key reused with a different body) stays REJECTED.
* Rows that are already FAILED when the migration runs are classified from their stored response status code, not guessed:
  4xx→REJECTED, 5xx→FAILED, and rows with no stored status stay NULL. **Limitation:** a stored 4xx status is *evidence* that the request was refused, not proof of the original business outcome (the status mapping, error handling or retry behaviour may have differed when the row was written). The backfill is therefore a best-effort classification, should be labelled as such, and must not be presented as an audited historical fact. (Read-only check on `novapay_test` before Stage 3: 3,848 FAILED rows, `response_status` 403 x273, 404 x222, 409 x9, 422 x3,344, so every existing FAILED row would classify as REJECTED and none as FAILED. Stage 3 must re-check before applying.)

## Decision 2: entry-level status is a derived view (read-only by use, not by PostgreSQL)
Options considered:
1. Mutable `status` column with a trigger exception for POSTED→REVERSED. **Rejected**: touches historical rows and weakens immutability.
2. Derived view over entries, journals and reversal links. **Chosen.**
3. Append-only status-event table. Valid but redundant, because the reversal journal is already the event.

Design (Stage 2): view `ledger_entries_with_status` exposing every `ledger_entries` column plus `status`:
* `REVERSED` if a POSTED `REVERSAL` journal has `reference_id` = the entry's `journal_id`;
* otherwise `POSTED` (entries exist only for POSTED journals);
* `PENDING` is never produced; it is unobservable because entries are written only when the journal posts.
**Implemented in migration 021 (Stage 2).** No new index was added: the existing unique partial index
`uq_one_posted_reversal_per_original ON journal_transactions (reference_id) WHERE transaction_type = 'REVERSAL' AND status = 'POSTED'`
has exactly the view's predicate, so a new index would be redundant (extra write cost, no read benefit). Measured on `novapay_test`
(122,548 entries, 1,131 posted reversals): the per-journal lookup is an *Index Only Scan* on that index (0 heap fetches, 0.11 ms);
a full-table `GROUP BY status` took 285 ms. The earlier Step 2 plan to add an index was corrected after this check.
No change to `ledger_entries`, its triggers, hashes or chain positions. Refunds, partial refunds, full refunds and chargebacks also
set `reference_id` but are **not** reversals, so they never mark the original REVERSED; only a posted `REVERSAL` journal does.

Compatibility: every historical entry classifies correctly with no data change; `verify_chain` is unaffected because the
hash has no status input. **Correction (Stage 2 review):** the view is *not* read-only at the PostgreSQL level. `information_schema.views` reports
`is_updatable = YES` and `is_insertable_into = YES` (every column except `status` is updatable), because it is a simple single-table view
that PostgreSQL rewrites onto `ledger_entries`. Consequences, verified from the catalog and `EXPLAIN` (which shows `Update on ledger_entries le` /
`Delete on ledger_entries le`):
* **UPDATE and DELETE through the view are rejected only because the rewritten statement fires the BEFORE UPDATE / BEFORE DELETE row triggers
  `prevent_ledger_update` / `prevent_ledger_delete` on `ledger_entries`** (`prevent_ledger_mutation()` raises *"Ledger entries are immutable. UPDATE and
  DELETE operations are prohibited."*). The view adds no protection of its own and removes none. Row triggers fire per matching row, so a statement that
  matches zero rows succeeds and changes nothing. Disabling those triggers would make the view writable, which is why they must stay enabled.
* **UPDATE of the `status` column** is rejected by PostgreSQL itself (the column is not updatable).
* **INSERT through the view is accepted by PostgreSQL** and lands in `ledger_entries`. `ledger_entries` has no INSERT trigger, so this is the same as inserting
  into the table directly, which the application role is allowed to do (the app writes entries that way). The view creates no new capability, but it is also
  not an insert barrier; hash-chain verification is what detects an entry that bypassed the posting service.
* Privileges on the view mirror the table owner's (`novapay` has INSERT/UPDATE/DELETE on both). No REVOKE was applied.
If a hard guarantee that the view cannot be written is wanted, options are `REVOKE INSERT, UPDATE, DELETE ON ledger_entries_with_status` (new migration; the owner
can re-grant) or `INSTEAD OF` triggers that raise. Not done; awaiting a decision. The comment in migration 021 that says the view "is not auto-updatable" is wrong;
it is left unedited because changing an applied migration changes its recorded checksum (the runner would report CHECKSUM_MISMATCH).

Remaining deviation: there is still no physical `status` column on `ledger_entries` (A2.3 says "column"). Status is available only through the view.

## Decision 3: scheduling (foundation implemented in Stage 4; jobs in Stages 5 and 6)
Docker Compose `scheduler` service (opt-in profile `scheduler`; nothing is enabled unless `NOVAPAY_SCHEDULER_JOBS` names a job), UTC, configurable times
(`NOVAPAY_SCHEDULE_<JOB>_AT`); duplicate protection through a `job_runs` table with `UNIQUE(job_name, run_date)` (**migration 024**; the number moved
from 023 because 023 became `failure_retryable`). End-of-day trial balance first (Stage 5).

**Run protocol (`scheduler_service.py`):** a worker must *claim* `(job, UTC date)` by winning the insert, or by taking over under a row lock a FAILED run
whose backoff elapsed and attempts < max, or a RUNNING run whose heartbeat is stale (default 15 min). SUCCEEDED runs are never repeated. Failure backoff is
exponential (60 s, 120 s, ... capped at 1 h) up to 5 attempts, after which the row stays FAILED for operator attention. Completion, failure and heartbeat are
guarded by the attempt number so a taken-over worker cannot overwrite its successor (`LostClaim`; reported as SKIPPED). Each job runs in its own session; every
run logs structured `job_*` events and publishes `scheduler:<job>` on `system_checks` (read by /health). A missed slot is run on the next tick of the same UTC
day; earlier days are not back-filled automatically (use `scripts/scheduler.py once JOB --date D`).

**Registered jobs (Stage 5), both strictly read-only** (`scheduled_jobs.py`): `eod_trial_balance` (default 23:55 UTC) computes the trial balance from the ledger as of the end of the run date, per currency, and **fails the run if any currency's debits differ from its credits** (the error names the currency and difference); `hash_chain_verification` (default 02:00 UTC) runs the same verifier as `scripts/verify_hashes.py` and fails the run on any finding (error: failed checks, first failed positions, first findings). Each job runs in one `REPEATABLE READ, READ ONLY` transaction (a write raises instead of persisting) and takes a transaction-scoped advisory lock keyed by job name, so executions cannot overlap even for different dates; a locked run fails as "already running" (transient) and is retried with backoff. Results are in `job_runs` (status, started/finished timestamps, run date, attempts, error, result incl. `duration_ms`) and the latest per job on `system_checks` as `scheduler:<job>`. Neither job repairs or rewrites anything. **Terminal vs transient failures:** `TrialBalanceUnbalanced` and `ChainVerificationFailed` derive from `TerminalJobFailure`. Such a run is marked FAILED with its full detail (`job_runs.error`, `system_checks`), **no `next_retry_at` is scheduled and the scheduler never retries it**; the next attempt requires an explicit operator action (`scripts/scheduler.py retry JOB --date D --operator NAME`), which records `claimed_by = operator:NAME`, logs `job_operator_retry`, and cannot override a SUCCEEDED run or a live RUNNING run. When a later attempt succeeds, the earlier failure is preserved in `job_runs.result` (`previous_error`, `previous_attempts`). Only the explicit allow-list of transient exceptions (see *Retry classification policy*) keeps the exponential backoff (60 s doubling to 1 h, 5 attempts); every other exception is terminal. Nothing in this code repairs, re-hashes or acknowledges anything. The scheduler itself still posts nothing.

**FX report-only job (Stage 6): `fx_revaluation_report`, default 23:30 UTC (`NOVAPAY_SCHEDULE_FX_REVALUATION_REPORT_AT`), registered in
`REPORT_ONLY` mode, disabled unless named in `NOVAPAY_SCHEDULER_JOBS`.** It is a *report*, not accounting revaluation: it is implemented in
`fx_revaluation_report.py`, which contains no write and does not import or call the posting handler (`transactions/fx.py`, type 23). It reads
inside one `REPEATABLE READ, READ ONLY` transaction under the job's advisory lock, so it cannot write and cannot overlap itself. It reports
(1) per-currency exposure (customer balances, 1050 FX position, INR equivalents, using the same definitions as `GET /fx/exposure`);
(2) each currency's rate, source, timestamps, age and status (`VALID`, `STALE`, `EXPIRED`, `MISSING`; a snapshot that is not yet valid counts as
missing, as in the live rate lookup); (3) the unrealised result revaluation *would* book: target = sum(foreign 1050 position x closing rate) +
1050-INR carrying, adjustment = target - what 4020 already carries (gain > 0, loss < 0, 4-decimal `Decimal`, ROUND_HALF_EVEN); (4) currencies
that could not be valued and errors such as a missing system account. **Nothing is invented or substituted:** a currency with exposure and no
`VALID` rate is listed in `unvalued` with its reason, and the aggregate `adjustment_inr` is then `null` (never computed from a partial set);
the figures for the currencies that could be valued are labelled `valued_foreign_positions_inr`. The difference is reported in **aggregate
only** (`attribution: AGGREGATE_ONLY`) because the INR carrying amount is held only in aggregate on 1050-INR; splitting it by currency would
need an invented cost basis, so per-currency market values are listed instead. The ledger is read as it is at execution time (as the handler
does), not rolled back to the run date; `evaluated_at` and the chain head (`ledger.last_position`, `last_hash`) are in the result.
**An incomplete valuation is not a job failure:** only new rates can fix it, so a retry would not help. The run SUCCEEDS with
`complete=false`, `system_checks` status `WARNING` (otherwise `OK`) and an `fx_report_incomplete` log event. Genuine failures follow the
normal classification: a lost connection or lock contention is transient (backoff), any other exception (including an attempted write,
which PostgreSQL rejects in the read-only transaction) is terminal and needs `scripts/scheduler.py retry`. **Actual accounting revaluation
(Dr/Cr 1050 and 4020, ADR-007) is unchanged and is NOT scheduled**; it remains an explicit, privileged API transaction guarded by
`ALREADY_REVALUED`. Unattended posting requires a separate, explicit approval and a separate change.

**Operator retry audit (migration 025, `job_run_events`).** `job_runs` keeps only the latest state of a run, so an operator retry would
overwrite the evidence of who restarted it and why. Every operator retry therefore also inserts one row into the append-only table
`job_run_events` **in the same transaction as the takeover** (so a refused claim leaves no event and an event cannot exist without the
takeover): `job_name`, `run_date`, `attempt` (the attempt number the retry starts), `operator`, optional `reason`, the replaced run's
`previous_status`, `previous_attempts` and `previous_error`, and `created_at`. Update and delete are rejected by trigger (same pattern as the
ledger), `UNIQUE (job_name, run_date, attempt, event_type)` prevents duplicate records, and the FK to `job_runs` ties each event to its run.
The record is written when the retry is claimed, so it persists whether the retried run then succeeds or fails again. Inspect with
`python scripts/scheduler.py history JOB [--date D]`. **Reason policy:** `--reason` is optional; a missing or blank reason is stored as NULL and
the retry is still audited (operator and previous failure are always recorded); a reason over 1000 characters (or a blank operator) is
rejected before anything changes, never truncated. Automatic retries and refused claims write no event. The table never references the
ledger, and no ledger row, hash or chain position is touched.

**Retry classification policy (explicit allow-list, implemented).** `scheduler_service.TRANSIENT_EXCEPTIONS` is exactly
SQLAlchemy `OperationalError`, SQLAlchemy `InterfaceError`, `ConnectionError`, `TimeoutError` and `JobBusy`. Only these are retried
automatically (exponential backoff 60 s doubling to 1 h, at most 5 attempts, after which the run is FAILED with no `next_retry_at` and needs
an operator). **Everything else is terminal**: `TrialBalanceUnbalanced`, `ChainVerificationFailed` and any unexpected exception such as
`ValueError`, `TypeError` or `KeyError` mark the run FAILED immediately with no `next_retry_at`; the scheduler never retries it and only
`scripts/scheduler.py retry JOB --date D --operator NAME [--reason TEXT]` can run it again (still audited in `job_run_events`). The decision is
`is_terminal(exc)`, which checks `TerminalJobFailure` **first**, so an integrity finding stays terminal even if its class were ever made to
derive from, or be listed with, a transient type. Operator retries use the same classification (a failed operator retry stays audited; a
transient failure inside one backs off normally). The `job_failed` log event carries `terminal`, `error`, `error_type` and the full
`traceback`. This replaces the earlier deny-list (only two terminal types), under which a deterministic bug was retried up to five times;
the change affects scheduling only, no ledger row, hash, chain position or balance. A future posting job still relies on its own
ledger-level idempotency guard (for FX revaluation, `ALREADY_REVALUED`), not on this classification. A third-party driver exception that
is not wrapped by SQLAlchemy would be terminal, which is the safe direction.

## Decision 4: no stale PROCESSING cleanup job (verified by real process kill, Stage 7)
A9 asks for a job that marks PROCESSING keys older than 5 minutes as FAILED. **Finding:** the PROCESSING row is INSERTed in the
request's bookkeeping transaction, which stays open until the row is COMPLETED/FAILED; it is never committed as PROCESSING. A process
killed at any lifecycle point (after the INSERT, before the journal COMMIT, after the journal COMMIT, after the bookkeeping COMMIT)
leaves no PROCESSING row: PostgreSQL rolls the dead connection back and a duplicate that was blocked on the unique index becomes the
owner. The only durable state that can exist without a bookkeeping row is a committed journal (kill between the journal and
bookkeeping commits); the globally unique ledger key `<user>:<key>:g<n>` prevents a second posting and a retry adopts that journal by its stored request hash (below).
Therefore **no cleanup job is added**: there is nothing for it to clean. A committed stale PROCESSING row can only come from legacy or
manual data; it is listed by the read-only `transaction_executor.stale_processing_keys()` and recovered by retrying the same request,
which takes it over under its row lock (same generation, same ledger key). A live owner is never taken over: its row is uncommitted,
so a duplicate blocks until the owner commits (it then replays) or dies (it then owns the key).

**Defect found and fixed (Stage 7), then replaced by a robust design (migration 026).** After a kill between the journal commit and the
bookkeeping commit, a retry re-ran `check_limits` before `post_transaction` could recognise its own journal; one-shot guards
(`BILL_ALREADY_PAID`, `ALREADY_BILLED`, `PROMO_ALREADY_USED`, `ALREADY_REVALUED`) rejected a request that had posted. The first fix skipped
`check_limits` for the request's own ledger key, but it still ran `handler.build` first (W1: state-dependent rejections, for example a rate that
had moved), the request hash was lost with the rolled-back row (W3: a change to a field that never reaches the ledger was accepted), a changed
retry stored a FAILED row with the new hash that poisoned the key for the original request (W4), and adoption was reported as a new posting
`201` (W5). W2 (the bypass was only tested for P2P and bill payment) is closed by making recovery independent of the handler.

**Persisted request hash (migration 026).** `journal_transactions.request_hash CHAR(64)` stores `canonical_hash(body)`: sha256 over the
endpoint and the complete original body (never the raw body). It is written by `post_transaction` in the same database transaction as the
journal and its entries, so it exists if and only if the journal does. It is **write-once**: a `BEFORE UPDATE OF request_hash` trigger rejects
any change (value to other value, value to NULL, NULL to value), so it is never overwritten by a replay or recovery and cannot be backfilled
later. A format CHECK (`^[0-9a-f]{64}$`, added NOT VALID so no historical row is scanned) guards new rows. The ledger, hash chain, chain
positions and all ledger triggers are untouched.

**Recovery order** (`_process_transaction`, after `_acquire` has established ownership of the key):
1. derive the ledger key `<user>:<key>:g<generation>`;
2. look up the journal under exactly that key (read-only, `_probe_journal`);
3. none: normal path (`build`, account locks, `check_limits`, `post_transaction`, 201);
4. stored hash equals the incoming hash: **adopt directly**; no `handler.build`, `check_limits` or state-dependent validation runs; nothing is posted;
   the key is marked COMPLETED (stored status 201, journal id, original-shaped body) and the call returns **200 with `Idempotent-Replayed: true`**,
   the established replay convention; the original journal id and details are returned; it is logged as `RECOVERED`, not `POSTED`;
5. the journal belongs to another user (`created_by`), has another `transaction_type`, or its stored hash differs: **409 `IDEMPOTENCY_CONFLICT`** with
   the same generic message for every cause (nothing about the journal is returned); both sessions are rolled back and **no idempotency row is
   persisted**, so the journal, entries, balances and original hash are unchanged and the original request can still recover with the same key.
   Adoption compares `created_by` (stripped, as `post_transaction` stores it) and `transaction_type` **before** the hash;
6. stored hash is NULL (legacy journal): see below.

`post_transaction` additionally compares the two hashes when both are present (defence in depth behind the idempotency layer).

**Legacy journals (posted before migration 026, NULL hash).** The original body cannot be reconstructed, so nothing is backfilled and a
NULL is **not** treated as an exact match. The conservative path rebuilds the request, skips only the one-shot guards for that exact ledger key
(they would trip over the request's own journal), and lets `post_transaction` verify type, creator, description, reference and every entry
(`IDEMPOTENCY_CONFLICT` otherwise); a match is returned as a replay (200). Limitations: for a legacy journal `build` still runs, so a
state-dependent rejection (moved rate, closed account) can still reject a retry that did post, and a change to a field that never reaches the
ledger cannot be detected. This only affects a crash window on journals that already existed when 026 was applied; every journal posted afterwards
has the hash. **Nothing is persisted on any failure of this branch** (follow-up fix): a changed retry (`IdempotencyConflictError` from the entry
comparison, or an error raised by `handler.build`) rolls the bookkeeping transaction back and returns the real error, so no FAILED row carrying the
retry's hash can answer the original request's next retry with 409. A build rejection returns the handler's own error (it cannot be told apart from a
legitimate state change), not a 409. Deployment: apply 026 before the application version that writes the column.

**Ledger-key ambiguity (`<user>:<key>:g<n>`).** User ids legitimately contain `:` (administrative actors such as `ADMIN:ops`; 31,437 such keys in
`novapay_test`), so they cannot be rejected, and the key format cannot change (historical journals must stay recoverable). Instead the **client key**
must not contain `:` (400 at the boundary, `_check_key_charset`): the key is then always the second-to-last segment, so two different (user, key)
pairs can never produce the same ledger key (user `a:b` + key `c` vs user `a` + key `b:c`). No existing key contains `:` in any database in use
(0 rows each in `novapay`, `novapay_test`, `novapay_crash_p1`). The ownership check above is the second layer for any journal created by an older version
with a colon key. Compatibility: a client that sent `:` in an idempotency key now gets 400, including for a replay of an old COMPLETED row; check with
`SELECT count(*) FROM idempotency_keys WHERE idempotency_key LIKE '%:%'` before deploying. Remaining limitation: a pre-existing journal under an ambiguous
ledger key stays unreachable by the other pair (it gets 409), which is safe but is a squatting nuisance. Identity normalisation (Decision 5) is still open.

Evidence and limits (24 h key expiry starts a new generation; the HTTP layer is not killed): `docs/crash-recovery-evidence.md`.

## Decision 5: identity normalisation at the authentication boundary (planned)
`created_by` is stripped inside `post_transaction` (P1 Step 1), while ownership checks, the ledger key, `idempotency_keys.user_id`
and the request log's `actor` use the raw header. The fix is to normalise once where the actor is established (strip, then
validate non-empty and length) and use that value everywhere. Tests will assert that the stored creator, ownership comparison,
idempotency key and transaction/request logs agree. Scheduled in the stages that touch authentication; recorded here so it is not lost.

## Deviations recorded (unchanged by this ADR unless noted)
* **[Superseded by Phase 1, see the update at the end of this ADR and ADR-009] Native partitioning of the live `ledger_entries`: documented deviation, not implemented.** No spike, scratch table or
  migration. Reasons are in ADR-003. The architecture analysis (unique-key rule, hash chain independent of physical placement,
  table rewrite needed, trigger bypass forbidden) is recorded in the P1 Step 2 report; the decision is to leave it for
  company approval.
* **[Superseded by Phase 1: migration 027 gives new rows UUID v7] UUID v7: documented deviation.** Identifiers stay UUID v4 (`gen_random_uuid()`), account ids stay BIGINT. Historical ids are not rewritten.
* **[Superseded by Phase 1: all seven states are persisted by migration 029] REVERSAL_PENDING: not applicable** (Decision 1).
* **Parquet:** implemented (Stage 8) as an optional `--format parquet` on `archive_partition.py export-cold`, using the optional `pyarrow`
  dependency (`backend/requirements-parquet.txt`, imported lazily; the application never requires it). CSV remains the default.
  Object storage (S3/Athena) is still not provided: files are written to a local directory for the operator to copy off-site.

## Consequences
* Lifecycle vocabulary of the PDF becomes visible through additive read-only surfaces, without touching ledger rows.
* Two states (INITIATED, REVERSAL_PENDING) have no persisted representation and are documented as such.
* Journal `REVERSED` remains a permitted but unused value; this is intentional and must not be changed to a write path.

> **Update (Phase 1):** Decision 1's statement that INITIATED and REVERSAL_PENDING are *not persisted* is **superseded**: migration 029 adds `transaction_lifecycle_events` (append-only, with a CHECK that allows exactly the transitions of spec A4.1) recorded for every request and for reversals, plus the `reversals` table of A5.3. The derived entry-level status view (Decision 2) is unchanged. See ADR-010.
