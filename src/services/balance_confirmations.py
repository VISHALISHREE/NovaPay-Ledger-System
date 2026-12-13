"""Third-party balance confirmations (Part C case study 3, question 2).

Wirecard's cash did not exist and the confirmations were forged. Controls implemented here:

  * AUTHENTICITY  a confirmation is accepted only with an HMAC-SHA256 signature over its canonical content, made with a key
                  PINNED in server configuration for that custodian and key id (NOVAPAY_CONFIRMATION_KEYS). An unknown
                  custodian/key, a wrong signature or any altered field is recorded as REJECTED_SIGNATURE and counts for nothing.
                  (HMAC is a shared secret; an asymmetric detached signature verified against a pinned public key is the
                  production target but needs the `cryptography` package, which this deployment does not ship.)
  * INDEPENDENCE  the submitter only records a document; this module never posts to the ledger. The ledger side of the
                  comparison is computed here from the immutable ledger, never supplied by the submitter.
  * REPLAY        a verified document hash can be accepted once (unique index).
  * MAKER-CHECKER a confirmed balance at or above NOVAPAY_CONFIRMATION_LARGE_THRESHOLD is ACCEPTED only after two distinct
                  approvers, neither the submitter; any rejection rejects it.
  * DISCREPANCY   a verified confirmation that differs from the ledger raises a deduplicated CRITICAL alert.
All rows are append-only (migration 035); status is derived, never updated.
"""

import hashlib
import hmac
import json
from decimal import Decimal, InvalidOperation

from sqlalchemy import text

from src import config
from src.database import SessionLocal
from src.errors import ApiError, bad_request, forbidden, not_found
from src.services import ops_service
from src.services.balance_service import get_normal_balance

Q4 = Decimal("0.0001")


def canonical_message(custodian, key_id, account_number, currency, confirmed_balance, as_of_date) -> bytes:
    bal = Decimal(str(confirmed_balance)).quantize(Q4)
    return "|".join(["NOVAPAY-BALANCE-CONFIRMATION-v1", custodian, key_id, account_number, currency, format(bal, "f"),
                     str(as_of_date)]).encode()


def sign(secret: str, message: bytes) -> str:
    return hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()


def _keys() -> dict:
    try:
        return json.loads(config.CONFIRMATION_KEYS_JSON or "{}")
    except ValueError:
        return {}


def _status(row, approvals, rejections) -> str:
    if row["outcome"] == "REJECTED_SIGNATURE":
        return "REJECTED"
    if rejections:
        return "REJECTED"
    if row["outcome"] == "DISCREPANCY":
        return "DISCREPANCY"
    if row["requires_two_approvals"]:
        return "ACCEPTED" if approvals >= 2 else "PENDING_APPROVAL"
    return "ACCEPTED"


def _load(db, cid) -> dict:
    row = db.execute(text("SELECT * FROM balance_confirmations WHERE confirmation_id = :c"), {"c": cid}).mappings().first()
    if row is None:
        raise not_found("CONFIRMATION_NOT_FOUND", "Confirmation not found.", {"confirmation_id": str(cid)})
    revs = db.execute(text("SELECT reviewer, decision, note, reviewed_at FROM confirmation_reviews "
                           "WHERE confirmation_id = :c ORDER BY reviewed_at"), {"c": cid}).mappings().all()
    a = sum(1 for r in revs if r["decision"] == "APPROVE")
    rj = sum(1 for r in revs if r["decision"] == "REJECT")
    d = {k: (str(v) if v is not None and not isinstance(v, (str, int, bool)) else v) for k, v in row.items()}
    d["reviews"] = [{k: (str(v) if k == "reviewed_at" else v) for k, v in r.items()} for r in revs]
    d["status"] = _status(row, a, rj)
    return d


def get(db, confirmation_id) -> dict:
    return _load(db, confirmation_id)


def submit(db, actor: str, body: dict) -> dict:
    """Record a custodian confirmation. Returns the stored row (including rejected forgeries, with HTTP 201 and
    status REJECTED so the attempt is visible); only malformed requests raise."""
    try:
        custodian = str(body["custodian"]).strip()
        key_id = str(body["key_id"]).strip()
        account_number = str(body["account_number"]).strip()
        currency = str(body["currency"]).strip().upper()
        balance = Decimal(str(body["confirmed_balance"])).quantize(Q4)
        as_of = str(body["as_of_date"])
        signature = str(body["signature"]).strip()
    except (KeyError, InvalidOperation):
        raise bad_request("custodian, key_id, account_number, currency, confirmed_balance, as_of_date and signature are required.")
    if not custodian or not key_id or len(currency) != 3 or len(signature) > 200:
        raise bad_request("Malformed confirmation.")
    acct = db.execute(text("""SELECT a.id, a.currency FROM financial_accounts a WHERE a.account_number = :n
                              AND a.owner_reference = 'NOVAPAY_SYSTEM'"""), {"n": account_number}).first()
    if acct is None:
        raise not_found("ACCOUNT_NOT_FOUND", "No such system account.", {"account_number": account_number})
    if acct[1].strip() != currency:
        raise bad_request("Currency does not match the account currency.")
    try:
        from datetime import date
        date.fromisoformat(as_of)
    except ValueError:
        raise bad_request("as_of_date must be YYYY-MM-DD.")

    msg = canonical_message(custodian, key_id, account_number, currency, balance, as_of)
    doc_hash = hashlib.sha256(msg + b"|" + signature.encode()).hexdigest()
    secret = (_keys().get(custodian) or {}).get(key_id)
    reject = None
    if secret is None:
        reject = "unknown custodian or key id"
    elif not hmac.compare_digest(sign(secret, msg), signature):
        reject = "signature does not verify"
    base = {"c": custodian, "k": key_id, "a": acct[0], "cur": currency, "b": balance, "d": as_of, "h": doc_hash,
            "s": signature, "u": actor}
    if reject:
        cid = db.execute(text("""INSERT INTO balance_confirmations (custodian,key_id,account_id,currency,confirmed_balance,
            as_of_date,document_sha256,signature,outcome,reject_reason,submitted_by) VALUES (:c,:k,:a,:cur,:b,:d,:h,:s,
            'REJECTED_SIGNATURE',:r,:u) RETURNING confirmation_id"""), {**base, "r": reject}).scalar_one()
        db.commit()
        _alert_forgery(custodian, key_id, account_number, reject)
        return _load(db, cid)

    dup = db.execute(text("SELECT confirmation_id FROM balance_confirmations WHERE document_sha256 = :h "
                          "AND outcome <> 'REJECTED_SIGNATURE'"), {"h": doc_hash}).scalar()
    if dup:
        raise ApiError(409, "CONFLICT", "TXN_4090", "This confirmation was already received (replay).",
                       {"confirmation_id": str(dup)})
    info = get_normal_balance(db, acct[0])
    head = db.execute(text("SELECT COALESCE(max(chain_position), 0) FROM ledger_entries")).scalar()
    ledger_balance = Decimal(str(info["balance"])).quantize(Q4)
    diff = (balance - ledger_balance).quantize(Q4)
    outcome = "MATCHED" if diff == 0 else "DISCREPANCY"
    large = abs(balance) >= Decimal(str(config.CONFIRMATION_LARGE_THRESHOLD))
    cid = db.execute(text("""INSERT INTO balance_confirmations (custodian,key_id,account_id,currency,confirmed_balance,as_of_date,
        document_sha256,signature,outcome,ledger_balance,difference,ledger_chain_position,requires_two_approvals,submitted_by)
        VALUES (:c,:k,:a,:cur,:b,:d,:h,:s,:o,:lb,:df,:cp,:l,:u) RETURNING confirmation_id"""),
                     {**base, "o": outcome, "lb": ledger_balance, "df": diff, "cp": head, "l": large}).scalar_one()
    db.commit()
    if outcome == "DISCREPANCY":
        _alert(db, "CRITICAL", f"Custodian {custodian} confirms {balance} {currency} for {account_number} but the ledger shows "
                               f"{ledger_balance} (difference {diff}).", f"confirmation-discrepancy-{account_number}-{as_of}",
               {"confirmation_id": str(cid), "difference": str(diff)})
    return _load(db, cid)


def review(db, actor: str, confirmation_id, decision: str, note: str | None = None) -> dict:
    decision = (decision or "").upper()
    if decision not in ("APPROVE", "REJECT"):
        raise bad_request("decision must be APPROVE or REJECT.")
    row = _load(db, confirmation_id)
    if row["outcome"] == "REJECTED_SIGNATURE":
        raise ApiError(422, "BUSINESS_RULE_VIOLATION", "TXN_4220", "A rejected confirmation cannot be reviewed.")
    if actor == row["submitted_by"]:
        raise forbidden("The submitter of a confirmation cannot review it (maker-checker).")
    if any(r["reviewer"] == actor for r in row["reviews"]):
        raise ApiError(409, "CONFLICT", "TXN_4090", "You have already reviewed this confirmation.")
    db.execute(text("INSERT INTO confirmation_reviews (confirmation_id, reviewer, decision, note) VALUES (:c,:r,:d,:n)"),
               {"c": confirmation_id, "r": actor, "d": decision, "n": (note or "")[:500] or None})
    db.commit()
    return _load(db, confirmation_id)


def _alert(db, severity, message, dedupe, details):
    own = SessionLocal()
    try:
        ops_service.raise_alert(own, severity, "RECONCILIATION", message, details, dedupe)
    finally:
        own.close()


def _alert_forgery(custodian, key_id, account_number, reason):
    own = SessionLocal()
    try:
        ops_service.raise_alert(own, "CRITICAL", "SECURITY",
                                f"Rejected forged or unverifiable balance confirmation from {custodian} ({reason}).",
                                {"custodian": custodian, "key_id": key_id, "account_number": account_number},
                                f"confirmation-forgery-{custodian}-{key_id}")
    finally:
        own.close()
