"""API-level transaction execution with per-user idempotency (spec A9).

Protocol
--------
1. A bookkeeping session ("idem") INSERTs the (user, key) row and keeps that
   transaction OPEN for the whole request. A concurrent duplicate's INSERT
   blocks on the unique index until we commit, then sees the stored result.
   If we crash, the row rolls back and the duplicate becomes the new owner.
2. A SEPARATE work session builds and posts the journal through
   ledger_service.post_transaction (which commits on its own).
3. The idem row is set COMPLETED/FAILED and committed.

The ledger key is "<user>:<client key>:g<generation>"; the existing global
UNIQUE(journal_transactions.idempotency_key) is the backstop that prevents a
duplicate posting even if step 3 never happens.
"""

import contextvars
import hashlib
import json
import logging
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from pydantic import ValidationError
from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert

from src import config
from src.database import SessionLocal
from src.errors import (
    ApiError, bad_request, business_rule, idempotency_conflict, retryable_conflict,
    insufficient_balance, validation_error,
)
from src.integrations import DependencyUnavailable, to_api_error
from src.models.idempotency import IdempotencyKey
from src.models.ledger import JournalTransaction, LedgerEntry
from src.services.account_service import AccountValidationError, lock_accounts
from src.services.balance_service import InsufficientBalanceError
from src.services.ledger_service import (
    IdempotencyConflictError, LedgerValidationError, post_transaction,
)
from src.services import lifecycle, posting_standards
from src.services.lifecycle import classify_failure, lifecycle_state
from src.services import retry_queue
from src.services.transactions import get_handler

ENDPOINT = "POST /api/v1/transactions"

# The validated payload of the request being processed, so _log can state amount and currency even when nothing posted.
_payload_var: contextvars.ContextVar = contextvars.ContextVar("novapay_payload", default=None)

# Admission gate: bounds in-flight requests so the two-connections-per-request
# design can never exhaust the DB pool (hold-and-wait starvation).
_gate = threading.BoundedSemaphore(config.MAX_CONCURRENT_TRANSACTIONS)
logger = logging.getLogger("novapay.transactions")


@dataclass
class Result:
    status_code: int
    body: dict
    replayed: bool = False


def canonical_hash(body: dict) -> str:
    text = json.dumps(
        {"endpoint": ENDPOINT, "body": body},
        sort_keys=True, separators=(",", ":"), default=str,
    )
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def translate(exc: Exception) -> ApiError | None:
    """Map domain exceptions to API errors (None = unexpected)."""

    if isinstance(exc, ApiError):
        return exc
    if isinstance(exc, DependencyUnavailable):
        return to_api_error(exc)
    if isinstance(exc, InsufficientBalanceError):
        return insufficient_balance(
            "Insufficient balance for this transaction.",
            {
                "account_id": exc.account_id,
                "available_balance": str(exc.available),
                "requested_amount": str(exc.requested),
            },
        )
    if isinstance(exc, AccountValidationError):
        return business_rule("ACCOUNT_INVALID", "TXN_4002", str(exc))
    if isinstance(exc, IdempotencyConflictError):
        return idempotency_conflict(str(exc))
    if isinstance(exc, (LedgerValidationError, TypeError)):
        return validation_error(str(exc))
    return None


def _has_posted_reversal(db, journal_id) -> bool:
    """Same predicate as the ledger_entries_with_status view (migration 021); served by
    uq_one_posted_reversal_per_original."""
    return db.execute(text(
        "SELECT EXISTS (SELECT 1 FROM journal_transactions WHERE reference_id = :j "
        "AND transaction_type = 'REVERSAL' AND status = 'POSTED')"), {"j": journal_id}).scalar_one()


def render_journal(db, journal_id) -> dict:
    journal = db.execute(
        select(JournalTransaction).where(
            JournalTransaction.journal_id == journal_id)
    ).scalar_one()
    entries = db.execute(
        select(LedgerEntry)
        .where(LedgerEntry.journal_id == journal_id)
        .order_by(LedgerEntry.chain_position)
    ).scalars().all()

    warnings = sorted({e.entry_metadata["rate_warning"] for e in entries if (e.entry_metadata or {}).get("rate_warning")})
    return {
        "journal_id": str(journal.journal_id),
        "transaction_type": journal.transaction_type,
        "status": journal.status,
        "lifecycle_state": lifecycle_state(journal.status, _has_posted_reversal(db, journal.journal_id)),
        "description": journal.description,
        "created_by": journal.created_by,
        "posted_at": journal.posted_at.isoformat() if journal.posted_at else None,
        "entries": [
            {
                "entry_id": str(e.entry_id),
                "account_id": e.account_id,
                "entry_type": e.entry_type,
                "amount": format(e.amount, ".4f"),
                "currency": e.currency.strip(),
                "narrative": e.narrative,
                "chain_position": e.chain_position,
            }
            for e in entries
        ],
        **({"warnings": warnings} if warnings else {}),
    }


def stale_processing_keys(db, older_than_seconds: int = 900) -> list[dict]:
    """READ-ONLY: committed idempotency rows still PROCESSING and untouched for `older_than_seconds`.

    This code never COMMITS a PROCESSING row (the INSERT lives in the request's open transaction and is rolled back if
    the process dies), so on a healthy system this list is empty; a row here means a legacy/manual/partial state. It is
    recovered simply by retrying the same request: `_acquire` takes the row over under its row lock.
    """
    rows = db.execute(text("""
        SELECT user_id, idempotency_key, generation, status, journal_id, expires_at, updated_at,
               EXTRACT(EPOCH FROM (now() - updated_at))::bigint AS age_seconds
        FROM idempotency_keys
        WHERE status = 'PROCESSING' AND updated_at < now() - make_interval(secs => :s)
        ORDER BY updated_at"""), {"s": older_than_seconds}).mappings().all()
    return [dict(r) for r in rows]


def _acquire(idem, user_id, key, request_hash):
    """Return ("OWN", generation) or ("REPLAY", stored_body)."""

    now = datetime.now(timezone.utc)
    expires = now + timedelta(hours=config.IDEMPOTENCY_TTL_HOURS)

    for _ in range(3):
        inserted = idem.execute(
            pg_insert(IdempotencyKey)
            .values(
                user_id=user_id, idempotency_key=key, generation=1,
                endpoint=ENDPOINT, request_hash=request_hash,
                status="PROCESSING", expires_at=expires,
            )
            .on_conflict_do_nothing(
                index_elements=["user_id", "idempotency_key"])
            .returning(IdempotencyKey.id)
        ).first()

        if inserted:
            return "OWN", 1

        existing = idem.execute(
            select(IdempotencyKey)
            .where(IdempotencyKey.user_id == user_id,
                   IdempotencyKey.idempotency_key == key)
            .with_for_update()
        ).scalar_one_or_none()

        if existing is None:
            continue

        if existing.expires_at <= now:
            existing.generation += 1
            existing.request_hash = request_hash
            existing.status = "PROCESSING"
            existing.response_status = None
            existing.response_body = None
            existing.failure_class = None
            existing.failure_retryable = None
            existing.failure_class_backfilled = False
            existing.journal_id = None
            existing.expires_at = expires
            existing.updated_at = now
            return "OWN", existing.generation

        if existing.request_hash != request_hash:
            raise idempotency_conflict(
                "Idempotency key was already used for a different request.")

        if existing.status == "COMPLETED":
            return "REPLAY", existing.response_body

        # FAILED (retry allowed) or an abandoned PROCESSING row.
        existing.status = "PROCESSING"
        existing.failure_class = None            # a retried key is no longer failed (ADR-008)
        existing.failure_retryable = None
        existing.failure_class_backfilled = False
        existing.updated_at = now
        return "OWN", existing.generation

    raise retryable_conflict("Could not acquire idempotency key; retry.")


class _RequestHashConflict(Exception):
    """Carries an API error that must be returned with NOTHING persisted (no FAILED/PROCESSING/COMPLETED idempotency row).

    Used when the journal found under this ledger key belongs to a different request or owner, and for every failure
    of the legacy (NULL-hash) recovery branch: committing a row that carries the retry's request hash would make the
    original request's own retry a 409 until the key expires."""

    def __init__(self, api_error):
        super().__init__(str(api_error))
        self.api_error = api_error


def _probe_journal(db, ledger_key):
    """READ-ONLY: the journal already posted under this ledger key, or None.

    Returns (journal_id, request_hash or None, created_by, transaction_type)."""
    row = db.execute(select(JournalTransaction.journal_id, JournalTransaction.request_hash,
                            JournalTransaction.created_by, JournalTransaction.transaction_type)
                     .where(JournalTransaction.idempotency_key == ledger_key)).first()
    if row is None:
        return None
    return (row.journal_id, (row.request_hash.strip() if row.request_hash else None),
            row.created_by, row.transaction_type)


def _same_owner_and_type(created_by, transaction_type, user_id, expected_type) -> bool:
    """Adoption and legacy recovery must never hand out another user's (or another type's) journal.

    `post_transaction` strips `created_by` before storing it, so the caller is compared the same way."""
    return created_by == user_id.strip() and transaction_type == expected_type


def _execute(work, handler, payload, user_id, ledger_key, request_hash, skip_limits=False):
    built = handler.build(work, payload, user_id)

    # Lock every involved account in one sorted call (deadlock-free), then
    # run limit checks against the locked, current state.
    lock_accounts(
        work,
        [e["account_id"] for e in built.entries] + list(built.extra_lock_ids),
    )
    # skip_limits is True only for a legacy journal (posted before migration 026, request_hash NULL) already found under
    # THIS request's ledger key: its one-shot guards (BILL_ALREADY_PAID, ...) would trip over the request's own journal.
    # post_transaction below still verifies every entry is identical (anything else is an IDEMPOTENCY_CONFLICT) and can
    # never post a second journal. A new key for the same business object always runs every check.
    if not skip_limits:
        handler.check_limits(work, payload, built)

    posting_standards.enforce(work, handler.transaction_type, built.entries)     # Part C case study 1: one standard for all teams

    posted = post_transaction(
        work,
        transaction_type=handler.transaction_type,
        idempotency_key=ledger_key,
        entries=built.entries,
        created_by=user_id,
        description=built.description,
        reference_id=built.reference_id,
        before_commit=lambda db, jid: handler.finalize(db, payload, built, jid),
        request_hash=request_hash,
    )
    return posted["journal_id"]


def _check_key_charset(client_key):
    """The ledger key is "<user>:<key>:g<n>". User ids legitimately contain ':' (for example "ADMIN:ops"), so the CLIENT
    key must not: then the key is always the second-to-last segment and two different (user, key) pairs can never produce
    the same ledger key (user "a:b" + key "c" vs user "a" + key "b:c"). No existing key contains ':' (checked on every
    database in use); a deployment with such keys must review them first (docs/deployment.md)."""
    if ":" in client_key:
        raise bad_request("X-Idempotency-Key must not contain ':'.")


def process_transaction(user_id, client_key, body, from_queue=False) -> Result:
    with _gate:
        return _process_transaction(user_id, client_key, body, from_queue)


def _process_transaction(user_id, client_key, body, from_queue=False) -> Result:
    started = time.perf_counter()

    if not user_id or len(user_id) > 100:
        raise bad_request("A valid X-User-Id (max 100 chars) is required.")
    if not client_key or len(client_key) > 128 or not client_key.isprintable():
        raise bad_request(
            "A valid X-Idempotency-Key (1-128 printable chars) is required.")
    _check_key_charset(client_key)
    if not isinstance(body, dict):
        raise bad_request("Request body must be a JSON object.")

    handler = get_handler(body.get("transaction_type", ""))
    if handler is None:
        raise business_rule(
            "UNSUPPORTED_TRANSACTION_TYPE", "TXN_4007",
            f"Unknown or unsupported transaction type "
            f"'{body.get('transaction_type')}'.")

    try:
        payload = handler.payload_model.model_validate(body.get("payload") or {})
        _payload_var.set(payload)
    except ValidationError as exc:
        lifecycle.record_rejected(user_id, client_key, handler.transaction_type, "invalid payload")
        raise validation_error(
            "Invalid transaction payload.",
            {"errors": [
                {"field": ".".join(str(p) for p in err["loc"]),
                 "message": err["msg"]}
                for err in exc.errors()
            ]},
        )

    request_hash = canonical_hash(body)

    if not from_queue:
        # A request already queued for retry (payment dependency down): answer with the queued state, never a second
        # posting. A different body under the same key is the usual 409.
        probe = SessionLocal()
        try:
            queued = retry_queue.find_active(probe, user_id, client_key)
        finally:
            probe.close()
        if queued is not None:
            if queued["request_hash"].strip() != request_hash:
                raise idempotency_conflict("Idempotency key was already used for a different request.")
            return Result(202, retry_queue.queued_body(queued))

    idem = SessionLocal()
    t_initiated = datetime.now(timezone.utc)

    try:
        try:
            mode, value = _acquire(idem, user_id, client_key, request_hash)
        except ApiError as conflict:
            if conflict.code == "TXN_4090":        # same key, different request: refused at validation (A4.1 REJECTED)
                lifecycle.record_rejected(user_id, client_key, handler.transaction_type, "idempotency key conflict")
            raise
        t_processing = datetime.now(timezone.utc)

        if mode == "REPLAY":
            idem.commit()
            return Result(200, value, replayed=True)

        ledger_key = f"{user_id}:{client_key}:g{value}"
        work = SessionLocal()

        adopted = False
        legacy = False
        try:
            # Crash recovery (ADR-008 Decision 4): ownership is established; look up the journal for EXACTLY this ledger
            # key BEFORE building or validating anything. A journal here means an earlier attempt committed and died
            # before its bookkeeping row did.
            found = _probe_journal(work, ledger_key)
            if found is not None:
                found_id, stored_hash, found_by, found_type = found
                if (not _same_owner_and_type(found_by, found_type, user_id, handler.transaction_type)
                        or (stored_hash is not None and stored_hash != request_hash)):
                    # Another user's journal, another transaction type, or a different original request under the same
                    # key. Nothing is written anywhere and NOTHING about the journal is returned (the message is the same
                    # for every cause): the journal, its entries and its hash are untouched, and the idempotency row
                    # (inserted in this still-open transaction) is rolled back, so the ORIGINAL request can still recover.
                    work.rollback()
                    idem.rollback()
                    _log(handler, user_id, client_key, None, "CONFLICT", started)
                    raise _RequestHashConflict(idempotency_conflict(
                        "Idempotency key was already used for a different request."))
                if stored_hash is not None:
                    journal_id = found_id        # identical request, same owner and type: adopt, no rebuild
                    adopted = True
                else:
                    # Legacy journal (NULL hash): identity cannot be proven from the hash, so it is NOT adopted blindly.
                    # build() runs and post_transaction verifies every entry matches; only the one-shot guards are skipped.
                    # ANY failure here (IdempotencyConflictError, a build rejection, ...) leaves nothing persisted, see below.
                    legacy = True
                    journal_id = _execute(work, handler, payload, user_id, ledger_key, request_hash, skip_limits=True)
                    adopted = True
            else:
                journal_id = _execute(work, handler, payload, user_id, ledger_key, request_hash)
            response = render_journal(work, journal_id)
        except _RequestHashConflict:
            raise                                # already rolled back; never persisted as FAILED
        except Exception as exc:
            work.rollback()
            api_error = translate(exc)
            if (isinstance(exc, DependencyUnavailable) and not from_queue
                    and exc.dependency == getattr(handler, "queue_on_unavailable", None)):
                return _queue_for_retry(idem, handler, user_id, client_key, request_hash, body, exc, api_error, started,
                                        t_initiated, t_processing)
            if api_error is None:
                idem.rollback()   # unexpected: leave no key behind
                _log(handler, user_id, client_key, None, "ERROR", started, exc)
                raise
            if legacy:
                # A journal already exists under this key, so a failed re-validation must not be stored: a FAILED row with
                # THIS request's hash would answer the original request's retry with 409 until the key expires. The caller
                # still receives the real error (409 for a changed request, the handler's error for a build rejection).
                idem.rollback()
                _log(handler, user_id, client_key, None, "CONFLICT", started, api_error)
                raise _RequestHashConflict(api_error)
            from src.errors import error_body
            row = idem.execute(
                select(IdempotencyKey).where(
                    IdempotencyKey.user_id == user_id,
                    IdempotencyKey.idempotency_key == client_key)
            ).scalar_one()
            row.status = "FAILED"
            row.response_status = api_error.status
            row.response_body = error_body(api_error, "stored")
            row.failure_class = classify_failure(api_error.status, api_error.retryable)
            row.failure_retryable = bool(api_error.retryable)
            row.failure_class_backfilled = False
            row.updated_at = datetime.now(timezone.utc)
            lifecycle.record_sequence(idem, user_id, client_key, handler.transaction_type, None, [
                ("INITIATED", t_initiated), ("PROCESSING", t_processing),
                ("FAILED", datetime.now(timezone.utc), f"{api_error.code} {api_error.message}")])
            idem.commit()
            _log(handler, user_id, client_key, None, "FAILED", started, api_error)
            raise api_error
        finally:
            work.close()

        row = idem.execute(
            select(IdempotencyKey).where(
                IdempotencyKey.user_id == user_id,
                IdempotencyKey.idempotency_key == client_key)
        ).scalar_one()
        row.status = "COMPLETED"
        row.response_status = 201
        row.response_body = response
        row.journal_id = journal_id
        row.updated_at = datetime.now(timezone.utc)
        lifecycle.record_sequence(idem, user_id, client_key, handler.transaction_type, journal_id, [
            ("INITIATED", t_initiated), ("PROCESSING", t_processing),
            ("POSTED", datetime.now(timezone.utc), "recovered after a crash" if adopted else None)])
        idem.commit()

        if handler.transaction_type == "FX_CONVERSION":
            _book_realised_fx(journal_id)
        if adopted:
            _log(handler, user_id, client_key, response, "RECOVERED", started)
            return Result(200, response, replayed=True)
        _log(handler, user_id, client_key, response, "POSTED", started)
        return Result(201, response)

    except _RequestHashConflict as conflict:
        idem.rollback()
        raise conflict.api_error
    except Exception:
        idem.rollback()
        raise
    finally:
        idem.close()


def _book_realised_fx(conversion_journal_id):
    """Spec A3.3: the realised gain/loss is created automatically when a conversion is processed. It is a follow-on journal
    (exactly-once by key); if it cannot be posted now the conversion stays valid and fx_realised.backfill_missing() books it
    later (run by the ops worker), so a failure here is logged, never raised to the customer."""
    try:
        from src.services import fx_realised
        fx_realised.post_realised_pl(conversion_journal_id)
    except Exception:                                    # noqa: BLE001
        logger.exception("realised FX follow-on failed for %s; backfill will retry", conversion_journal_id)


def _queue_for_retry(idem, handler, user_id, client_key, request_hash, body, exc, api_error, started,
                     t_initiated, t_processing):
    """The payment dependency is down: store the request in the retry queue (same transaction as the FAILED/retryable
    idempotency row), answer 202 and let the retry worker post it later through the normal pipeline."""
    from src.errors import error_body
    row = idem.execute(select(IdempotencyKey).where(IdempotencyKey.user_id == user_id,
                                                   IdempotencyKey.idempotency_key == client_key)).scalar_one()
    row.status = "FAILED"
    row.response_status = api_error.status
    row.response_body = error_body(api_error, "stored")
    row.failure_class = classify_failure(api_error.status, True)
    row.failure_retryable = True
    row.failure_class_backfilled = False
    row.updated_at = datetime.now(timezone.utc)
    queued = retry_queue.enqueue(idem, user_id, client_key, request_hash, body, exc.dependency, api_error.message)
    lifecycle.record_sequence(idem, user_id, client_key, handler.transaction_type, None, [
        ("INITIATED", t_initiated), ("PROCESSING", t_processing),
        ("FAILED", datetime.now(timezone.utc), f"queued for retry: {exc.dependency} unavailable")])
    idem.commit()
    _log(handler, user_id, client_key, None, "QUEUED", started, api_error)
    return Result(202, retry_queue.queued_body(queued))


def _log(handler, user_id, key, response, status, started, error=None):
    from src import metrics
    metrics.record(handler.transaction_type, status, round((time.perf_counter() - started) * 1000, 2))
    entries = (response or {}).get("entries", [])
    amount, currency = _log_amount(entries, _payload_var.get())
    logger.info(json.dumps({
        "event": "transaction",
        "transaction_id": (response or {}).get("journal_id"),
        "type": handler.transaction_type,
        "amount": amount,
        "currency": currency,
        "status": status,
        "user_id": user_id,
        "idempotency_key": key,
        "account_ids": sorted({e["account_id"] for e in entries}),
        "duration_ms": round((time.perf_counter() - started) * 1000, 2),
        "error": str(error) if error else None,
    }))


def _log_amount(entries, payload):
    """Spec A10.3 asks every transaction log to carry amount and currency. Posted: the journal's total debits per currency (a string
    and a code for a single-currency journal, objects keyed by currency otherwise). Not posted: the amount/currency the request carried."""
    if entries:
        totals = {}
        for e in entries:
            if e["entry_type"] == "DEBIT":
                totals[e["currency"]] = totals.get(e["currency"], 0) + Decimal(e["amount"])
        if len(totals) == 1:
            (cur, total), = totals.items()
            return format(total, ".4f"), cur
        return {c: format(t, ".4f") for c, t in sorted(totals.items())}, sorted(totals)
    amount = next((getattr(payload, a) for a in ("amount", "principal", "gross_amount") if payload is not None and hasattr(payload, a)), None)
    currency = getattr(payload, "currency", None) if payload is not None else None
    return (format(Decimal(amount), ".4f") if amount is not None else None), currency
