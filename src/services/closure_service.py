"""Account closure with outstanding obligations (spec B6 scenario 4).

The customer (owner_reference) has a wallet balance, reward points, a pending merchant refund and a foreign-currency wallet.
Closure is an orchestrated, resumable, idempotent process; every money movement is an ordinary transaction that goes through
the normal pipeline (locks, balance rules, hash chain, idempotency keys derived from the closure id), so closing an account
can never create an unbalanced or duplicated posting:

  start     all of the owner's wallets become CLOSING: every new transaction is refused except those closure needs
            (FX conversion of foreign balances, redemption of reward points, the sweep, refund settlement)
  refunds   a PENDING merchant refund must settle (or be explicitly cancelled, e.g. the merchant agrees) before closure continues
  convert   every foreign-currency balance is converted to INR at the current rate snapshot (type 15)
  redeem    all reward points are redeemed into the INR wallet (type 19: points x NOVAPAY_REWARD_POINT_VALUE, 0.25 by default)
  sweep     ACCOUNT_CLOSURE_SWEEP (type 20): the INR wallet is debited to zero and paid to the nominated bank account; the wallet
            is marked CLOSED with a timestamp; the other (now empty) wallets are closed too
  statement the final statement covering the entire lifetime of every wallet is generated and its SHA-256 recorded

Closed accounts accept no further entries: the transaction handlers refuse them AND a database trigger rejects the insert.
"""

import hashlib
import json
from datetime import datetime, timezone
from decimal import Decimal
from uuid import UUID

from sqlalchemy import text

from src import config
from src.errors import ApiError, bad_request, business_rule, not_found
from src.services import report_service
from src.services.transactions.campaigns import points_balance

STEPS_LIMIT = 200


def _now():
    return datetime.now(timezone.utc)


def _uuid(value, what):
    try:
        return UUID(str(value))
    except ValueError:
        raise not_found(f"{what}_NOT_FOUND", f"{what.replace('_', ' ').title()} not found.")


# ------------------------------------------------------------------ pending merchant refunds

def create_pending_refund(db, actor, account_id, original_journal_id, amount, reason):
    amount = Decimal(str(amount))
    if amount <= 0:
        raise bad_request("amount must be positive.")
    acct = db.execute(text("SELECT id, currency, owner_reference FROM financial_accounts WHERE id = :a"), {"a": account_id}).first()
    if acct is None:
        raise not_found("ACCOUNT_NOT_FOUND", f"Account {account_id} does not exist.")
    orig = db.execute(text("SELECT transaction_type, status FROM journal_transactions WHERE journal_id = :j"),
                      {"j": original_journal_id}).first()
    if orig is None or orig[1] != "POSTED":
        raise not_found("TRANSACTION_NOT_FOUND", "Original transaction not found or not POSTED.")
    merchant = db.execute(text("SELECT metadata->>'merchant_id' FROM ledger_entries WHERE journal_id = :j AND metadata ? 'merchant_id' LIMIT 1"),
                          {"j": original_journal_id}).scalar()
    rid = db.execute(text("""
        INSERT INTO pending_refunds (account_id, original_journal_id, amount, currency, merchant_id, reason, initiated_by)
        VALUES (:a, :j, :m, :c, :mid, :r, :by) RETURNING refund_id"""),
        {"a": account_id, "j": original_journal_id, "m": amount, "c": acct[1].strip(), "mid": merchant,
         "r": (reason or "merchant refund")[:200], "by": actor}).scalar_one()
    db.commit()
    return get_pending_refund(db, rid)


def get_pending_refund(db, refund_id):
    r = db.execute(text("""
        SELECT refund_id, account_id, original_journal_id, amount, currency, merchant_id, reason, status, initiated_by, initiated_at,
               resolved_by, resolved_at, settlement_journal_id, resolution_note FROM pending_refunds WHERE refund_id = :i"""),
                   {"i": _uuid(refund_id, "REFUND")}).mappings().first()
    if r is None:
        raise not_found("REFUND_NOT_FOUND", "Pending refund not found.")
    return {k: (str(v) if k in ("refund_id", "original_journal_id", "settlement_journal_id") and v is not None
                else format(v, ".4f") if k == "amount" else v.isoformat() if hasattr(v, "isoformat") else v)
            for k, v in dict(r).items()}


def settle_pending_refund(refund_id, actor):
    """Post the refund through the normal pipeline (idempotent: key derived from the refund id) and mark it SETTLED."""
    from src.database import SessionLocal
    from src.services.transaction_executor import process_transaction

    rid = _uuid(refund_id, "REFUND")
    db = SessionLocal()
    try:
        row = db.execute(text("SELECT * FROM pending_refunds WHERE refund_id = :i FOR UPDATE"), {"i": rid}).mappings().first()
        if row is None:
            raise not_found("REFUND_NOT_FOUND", "Pending refund not found.")
        if row["status"] == "CANCELLED":
            raise business_rule("REFUND_CANCELLED", "TXN_4052", "The pending refund was cancelled.")
        payload = {"original_journal_id": str(row["original_journal_id"]), "currency": row["currency"].strip(),
                   "reason": row["reason"], "amount": format(row["amount"], "f")}
        res = process_transaction(actor, f"pending-refund-{rid}", {"transaction_type": "REFUND_PARTIAL", "payload": payload})
        db.execute(text("""UPDATE pending_refunds SET status = 'SETTLED', resolved_by = :a, resolved_at = now(),
                           settlement_journal_id = :j WHERE refund_id = :i AND status = 'PENDING'"""),
                   {"a": actor, "j": res.body["journal_id"], "i": rid})
        db.commit()
        return get_pending_refund(db, rid)
    finally:
        db.close()


def cancel_pending_refund(db, refund_id, actor, note=None):
    rid = _uuid(refund_id, "REFUND")
    row = db.execute(text("""UPDATE pending_refunds SET status = 'CANCELLED', resolved_by = :a, resolved_at = now(), resolution_note = :n
                             WHERE refund_id = :i AND status = 'PENDING' RETURNING refund_id"""), {"a": actor, "n": note, "i": rid}).first()
    if row is None:
        get_pending_refund(db, rid)                 # 404 if missing
        raise bad_request("Only a PENDING refund can be cancelled.")
    db.commit()
    return get_pending_refund(db, rid)


# ------------------------------------------------------------------ closure

def _owner_wallets(db, owner):
    return db.execute(text("""
        SELECT f.id, trim(f.currency) AS currency, f.status, c.account_code FROM financial_accounts f
        JOIN account_catalog c ON c.id = f.catalog_id
        WHERE f.owner_reference = :o AND c.account_code IN ('1001', '1002', '1003') ORDER BY f.id"""), {"o": owner}).mappings().all()


def _closure_row(db, closure_id):
    r = db.execute(text("SELECT * FROM account_closures WHERE closure_id = :i"), {"i": _uuid(closure_id, "CLOSURE")}).mappings().first()
    if r is None:
        raise not_found("CLOSURE_NOT_FOUND", "Account closure not found.")
    return r


def render_closure(db, closure_id):
    r = _closure_row(db, closure_id)
    fs = r["final_statement"]
    return {"closure_id": str(r["closure_id"]), "owner_reference": r["owner_reference"], "status": r["status"],
            "requested_by": r["requested_by"], "bank_reference": r["bank_reference"], "steps": r["steps"],
            "payout": ({"total": format(r["payout_total"], ".4f"), "currency": r["payout_currency"].strip(),
                        "sweep_journal_id": str(r["sweep_journal_id"])} if r["payout_total"] is not None else None),
            "final_statement": ({"sha256": fs["sha256"], "wallets": [{k: w[k] for k in ("account_id", "currency", "entries", "opening_balance", "closing_balance")}
                                                                      for w in fs["wallets"]], "generated_at": fs["generated_at"]} if fs else None),
            "started_at": r["started_at"].isoformat(), "completed_at": r["completed_at"].isoformat() if r["completed_at"] else None}


def start_closure(db, owner, actor, bank_reference, final_statement_acknowledged):
    if not final_statement_acknowledged:
        raise business_rule("COMPLIANCE_REJECTED", "TXN_4004", "The final statement must be acknowledged.")
    if not bank_reference or not str(bank_reference).strip() or len(str(bank_reference)) > 64:
        raise bad_request("bank_reference (the nominated bank account, max 64 chars) is required.")
    wallets = _owner_wallets(db, owner)
    if not wallets:
        raise not_found("ACCOUNT_NOT_FOUND", "The owner has no wallets.")
    if any(w["status"] == "CLOSED" for w in wallets) and not any(w["status"] in ("ACTIVE", "CLOSING") for w in wallets):
        raise business_rule("ACCOUNT_INVALID", "TXN_4002", "All of the owner's accounts are already closed.")
    open_row = db.execute(text("SELECT closure_id FROM account_closures WHERE owner_reference = :o AND status IN ('IN_PROGRESS','WAITING_REFUND')"),
                          {"o": owner}).first()
    if open_row:
        raise business_rule("CLOSURE_IN_PROGRESS", "TXN_4053", "A closure is already in progress for this owner.", {"closure_id": str(open_row[0])})
    row = db.execute(text("""INSERT INTO account_closures (owner_reference, requested_by, bank_reference, steps)
                             VALUES (:o, :a, :b, CAST(:s AS jsonb)) RETURNING closure_id"""),
                     {"o": owner, "a": actor, "b": str(bank_reference).strip(),
                      "s": json.dumps([{"step": "BLOCK_TRANSACTIONS", "status": "DONE", "at": _now().isoformat(),
                                        "detail": "wallets set to CLOSING; only closure transactions are permitted"}])}).first()
    db.execute(text("UPDATE financial_accounts SET status = 'CLOSING' WHERE id = ANY(:ids) AND status = 'ACTIVE'"),
               {"ids": [w["id"] for w in wallets]})
    db.commit()
    return render_closure(db, row[0])


def _add_step(db, closure_id, step, status, detail=None, **extra):
    entry = {"step": step, "status": status, "at": _now().isoformat(), "detail": detail, **extra}
    db.execute(text("UPDATE account_closures SET steps = steps || CAST(:s AS jsonb) WHERE closure_id = :i"),
               {"s": json.dumps([entry], default=str), "i": closure_id})
    db.commit()


def _balance(db, wallet_id):
    from src.services.transactions.common import balance_as_of
    return balance_as_of(db, wallet_id, _now())


def advance_closure(closure_id, actor):
    """Run every closure step that can run now. Safe to call repeatedly (each posting uses a key derived from the closure id)."""
    from src.database import SessionLocal
    from src.services.transaction_executor import process_transaction

    cid = _uuid(closure_id, "CLOSURE")
    db = SessionLocal()
    try:
        c = _closure_row(db, cid)
        if c["status"] == "COMPLETED":
            return render_closure(db, cid)
        if c["status"] == "CANCELLED":
            raise business_rule("CLOSURE_CANCELLED", "TXN_4054", "The closure was cancelled.")
        owner = c["owner_reference"]
        wallets = _owner_wallets(db, owner)
        inr = next((w for w in wallets if w["currency"] == config.BASE_CURRENCY and w["status"] in ("ACTIVE", "CLOSING")), None)
        if inr is None:
            raise business_rule("ACCOUNT_INVALID", "TXN_4002", "The owner has no open INR wallet to receive the consolidated balance.")

        # 1. pending merchant refunds must settle (or be cancelled) first
        pending = db.execute(text("""SELECT refund_id, amount FROM pending_refunds p JOIN financial_accounts f ON f.id = p.account_id
                                     WHERE f.owner_reference = :o AND p.status = 'PENDING'"""), {"o": owner}).all()
        if pending:
            db.execute(text("UPDATE account_closures SET status = 'WAITING_REFUND' WHERE closure_id = :i"), {"i": cid})
            db.commit()
            _add_step(db, cid, "WAIT_PENDING_REFUND", "WAITING",
                      f"{len(pending)} pending merchant refund(s) totalling {sum(Decimal(a) for _, a in pending):.4f} must settle or be cancelled",
                      refunds=[str(r) for r, _ in pending])
            return render_closure(db, cid)
        db.execute(text("UPDATE account_closures SET status = 'IN_PROGRESS' WHERE closure_id = :i AND status = 'WAITING_REFUND'"), {"i": cid})
        db.commit()

        # 2. convert foreign balances to INR
        for w in wallets:
            if w["currency"] == config.BASE_CURRENCY or w["status"] not in ("ACTIVE", "CLOSING"):
                continue
            bal = _balance(db, w["id"])
            if bal <= 0:
                continue
            res = process_transaction(actor, f"closure-{cid}-fx-{w['currency']}", {
                "transaction_type": "FX_CONVERSION",
                "payload": {"source_account_id": w["id"], "target_account_id": inr["id"], "amount": format(bal, "f"),
                            "purpose_code": "CLOSURE"}})
            _add_step(db, cid, f"CONVERT_{w['currency']}", "DONE", f"converted {bal:.4f} {w['currency']} to INR",
                      journal_id=res.body["journal_id"], warnings=res.body.get("warnings"))

        # 3. redeem every reward point into the INR wallet
        pts = points_balance(db, inr["id"])
        if pts >= config.MIN_REDEMPTION_POINTS:
            res = process_transaction(actor, f"closure-{cid}-points", {
                "transaction_type": "REWARD_POINTS_REDEMPTION", "payload": {"account_id": inr["id"], "points": pts}})
            _add_step(db, cid, "REDEEM_POINTS", "DONE", f"{pts} points x {config.REWARD_POINT_VALUE} redeemed",
                      journal_id=res.body["journal_id"])
        elif pts > 0:
            _add_step(db, cid, "REDEEM_POINTS", "SKIPPED",
                      f"{pts} points are below the minimum redemption of {config.MIN_REDEMPTION_POINTS} and are forfeited on closure")

        # 4. sweep the INR wallet to the nominated bank account and close
        bal = _balance(db, inr["id"])
        if bal > 0:
            res = process_transaction(actor, f"closure-{cid}-sweep", {
                "transaction_type": "ACCOUNT_CLOSURE_SWEEP",
                "payload": {"account_id": inr["id"], "currency": config.BASE_CURRENCY, "beneficiary_verified": True,
                            "beneficiary_reference": c["bank_reference"], "final_statement_acknowledged": True}})
            sweep_journal = res.body["journal_id"]
            swept = sum(Decimal(e["amount"]) for e in res.body["entries"] if e["account_id"] == inr["id"] and e["entry_type"] == "CREDIT")
            _add_step(db, cid, "SWEEP", "DONE", f"{swept:.4f} INR paid to {c['bank_reference']}", journal_id=sweep_journal)
        else:
            sweep_journal, swept = None, Decimal(0)
            _add_step(db, cid, "SWEEP", "SKIPPED", "no balance to pay out")

        # 5. close the remaining (empty) wallets with a timestamp
        db.execute(text("UPDATE financial_accounts SET status = 'CLOSED', closed_at = COALESCE(closed_at, now()) "
                        "WHERE owner_reference = :o AND id = ANY(:ids) AND status IN ('ACTIVE', 'CLOSING')"),
                   {"o": owner, "ids": [w["id"] for w in wallets]})
        db.commit()

        # 6. final statement for the entire lifetime of every wallet
        statement = final_statement(db, owner)
        db.execute(text("""UPDATE account_closures SET status = 'COMPLETED', payout_total = :p, payout_currency = :c, sweep_journal_id = :j,
                           final_statement = CAST(:fs AS jsonb), completed_at = now() WHERE closure_id = :i"""),
                   {"p": swept, "c": config.BASE_CURRENCY, "j": sweep_journal, "fs": json.dumps(statement, default=str), "i": cid})
        db.commit()
        _add_step(db, cid, "FINAL_STATEMENT", "DONE", f"sha256 {statement['sha256']}")
        return render_closure(db, cid)
    except ApiError:
        db.rollback()
        raise
    finally:
        db.close()


def final_statement(db, owner):
    """Every entry of every wallet of `owner`, from the first posting to the last, with running balances."""
    wallets = []
    for w in _owner_wallets(db, owner):
        page, entries, head = 1, [], None
        while True:
            s = report_service.account_statement(db, w["id"], None, None, page, 500)
            head = head or s
            entries += s["entries"]
            if page >= s["pagination"]["total_pages"]:
                break
            page += 1
        wallets.append({"account_id": w["id"], "currency": w["currency"], "opening_balance": head["opening_balance"],
                        "closing_balance": head["closing_balance"], "total_debits": head["total_debits"],
                        "total_credits": head["total_credits"], "entries": len(entries), "lines": entries})
    body = {"owner_reference": owner, "wallets": wallets, "scope": "entire account lifetime (no date filter)",
            "generated_at": _now().isoformat()}
    digest = hashlib.sha256(json.dumps({k: body[k] for k in ("owner_reference", "wallets")}, sort_keys=True, default=str).encode()).hexdigest()
    return {**body, "sha256": digest}


def cancel_closure(db, closure_id, actor):
    cid = _uuid(closure_id, "CLOSURE")
    c = _closure_row(db, cid)
    if c["status"] not in ("IN_PROGRESS", "WAITING_REFUND"):
        raise bad_request(f"A {c['status']} closure cannot be cancelled.")
    swept = db.execute(text("SELECT 1 FROM financial_accounts WHERE owner_reference = :o AND status = 'CLOSED'"), {"o": c["owner_reference"]}).first()
    if swept:
        raise business_rule("CLOSURE_IRREVERSIBLE", "TXN_4055", "An account was already closed; the closure cannot be cancelled.")
    db.execute(text("UPDATE financial_accounts SET status = 'ACTIVE' WHERE owner_reference = :o AND status = 'CLOSING'"), {"o": c["owner_reference"]})
    db.execute(text("UPDATE account_closures SET status = 'CANCELLED', completed_at = now() WHERE closure_id = :i"), {"i": cid})
    db.commit()
    _add_step(db, cid, "CANCELLED", "DONE", f"cancelled by {actor}; wallets reactivated")
    return render_closure(db, cid)
