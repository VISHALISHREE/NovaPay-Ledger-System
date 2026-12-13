"""Journal-entry standardisation framework (Part C, case study 1, question 3).

Paytm's inconsistent cashback-reversal / promotional-credit entry patterns came from product teams inventing their own
shapes. Here every journal built by a handler must pass the same machine-checked standard BEFORE it is posted (in the
transaction executor, so a team cannot bypass it without bypassing the whole API):

  S1 STRUCTURE     at least two lines.
  S2 NARRATIVE     every line has a non-empty narrative and `reference_type` equal to the transaction type.
  S3 LIABILITY     per currency, the net change of customer wallets equals the net change of the customer-liability account
                   2001 (ADR-006 invariant, enforced for EACH journal, so the invariant can never drift across journals).
  S4 COMPONENTS    a line's `metadata.component` is one of the reviewed vocabulary (typos and ad-hoc tags are rejected).
  S5 ACCOUNTS      a transaction type may only touch the system accounts in its catalogue entry (plus the fee/tax accounts any
                   charge may use: 1001, 2001, 2020, 4001). A new product that needs a new account must change this
                   catalogue in code review. REVERSAL, which mirrors any original, is exempt from S5.

Mode (NOVAPAY_POSTING_STANDARDS): `enforce` (default) rejects a violating journal with a 500 POSTING_STANDARD_VIOLATION (it
is a programming error, not a client error); `warn` logs and counts it but posts; `off` disables the check. The same checks
run over history through `audit_journals`, used as a regression guard.
"""

import json
import logging
from decimal import Decimal

from sqlalchemy import text

from src import config
from src.errors import ApiError

logger = logging.getLogger("novapay.standards")

COMMON = frozenset({"1001", "2001", "2020", "4001"})
COMPONENTS = frozenset({
    "BANK_TRANSFER", "CASHBACK", "CHARGEBACK_FEE", "COLLECTION", "CONVENIENCE_FEE", "EMI_TOTAL", "FEE", "FX_MARKUP",
    "FX_SOURCE", "FX_TARGET", "GATEWAY", "GST", "INTEREST", "LOAN_PRINCIPAL", "MAINTENANCE_FEE", "PAYABLE", "PENALTY",
    "PRINCIPAL", "PROCEEDS", "PROCESSING_FEE", "PROMO", "REDEMPTION", "SETTLEMENT_FEE", "TAX", "TCS", "TRANSFER_FEE"})
# transaction type -> system account codes it may touch besides COMMON; None = unrestricted (REVERSAL mirrors any original)
CATALOGUE: dict[str, frozenset | None] = {
    "CUSTOMER_DEPOSIT": frozenset(), "CUSTOMER_DEPOSIT_CARD": frozenset({"2002", "5001"}),
    "CUSTOMER_WITHDRAWAL": frozenset(), "ACCOUNT_CLOSURE_SWEEP": frozenset({"1020"}),
    "P2P_TRANSFER": frozenset(), "P2P_TRANSFER_INTERNATIONAL": frozenset({"1050", "4003"}),
    "MERCHANT_PAYMENT_QR": frozenset({"1010", "2002"}), "MERCHANT_PAYMENT_ONLINE": frozenset({"1010", "2002", "5001"}),
    "BILL_PAYMENT": frozenset({"1010", "2002"}), "INTEREST_ACCRUAL": frozenset({"2010", "5003"}),
    "INTEREST_PAYOUT": frozenset({"2010"}), "MONTHLY_MAINTENANCE_FEE": frozenset(),
    "CASHBACK_CREDIT": frozenset({"5002"}), "PROMOTIONAL_CREDIT": frozenset({"5002"}),
    "LOAN_DISBURSEMENT": frozenset({"1020"}), "LOAN_EMI_PAYMENT": frozenset({"1020", "4002"}),
    "CHARGEBACK": frozenset({"1010", "2002"}), "REWARD_POINTS_GRANT": frozenset({"2040", "5002"}),
    "REWARD_POINTS_REDEMPTION": frozenset({"2040"}),
    "FX_CONVERSION": frozenset({"1050", "4003"}), "FX_REVALUATION": frozenset({"1050", "4020"}),
    "FX_REALISED_PL": frozenset({"1050", "4003", "4020", "5010"}),
    "REFUND_FULL": frozenset({"1010", "2002"}), "REFUND_PARTIAL": frozenset({"1010", "2002"}),
    "MERCHANT_SETTLEMENT": frozenset({"1010", "1040", "2002"}),
    "REVERSAL": None,
}

SYSTEM_OWNER = "NOVAPAY_SYSTEM"
WALLET_CODES = frozenset({"1001", "1002", "1003"})


def mode() -> str:
    m = config.POSTING_STANDARDS_MODE
    return m if m in ("off", "warn", "enforce") else "enforce"


def _roles(db, account_ids) -> dict:
    rows = db.execute(text("""
        SELECT a.id, c.account_code, a.owner_reference = :sys FROM financial_accounts a
        JOIN account_catalog c ON c.id = a.catalog_id WHERE a.id = ANY(:ids)"""),
                      {"sys": SYSTEM_OWNER, "ids": list(set(account_ids))}).all()
    return {r[0]: (r[1], bool(r[2])) for r in rows}


def check_lines(transaction_type: str, lines: list[dict], roles: dict) -> list[dict]:
    """Pure check. `lines` = [{account_id, entry_type, amount, currency, narrative, reference_type, metadata}];
    `roles` = {account_id: (catalog_code, is_system)}. Returns a list of {rule, message} (empty = conforms)."""
    v: list[dict] = []
    if len(lines) < 2:
        v.append({"rule": "S1", "message": "a journal needs at least two lines"})
    for i, ln in enumerate(lines):
        if not str(ln.get("narrative") or "").strip():
            v.append({"rule": "S2", "message": f"line {i} has no narrative"})
        if ln.get("reference_type") != transaction_type:
            v.append({"rule": "S2", "message": f"line {i} reference_type {ln.get('reference_type')!r} != {transaction_type!r}"})
        comp = (ln.get("metadata") or {}).get("component")
        if comp is not None and comp not in COMPONENTS:
            v.append({"rule": "S4", "message": f"line {i} uses unreviewed component {comp!r}"})
    net: dict[str, list[Decimal]] = {}
    for ln in lines:
        code, is_system = roles.get(ln["account_id"], (None, None))
        cur = str(ln["currency"]).strip()
        amt = Decimal(str(ln["amount"]))
        wal, liab = net.setdefault(cur, [Decimal(0), Decimal(0)])
        if code in WALLET_CODES and not is_system:
            net[cur][0] += amt if ln["entry_type"] == "DEBIT" else -amt
        elif code == "2001" and is_system:
            net[cur][1] += amt if ln["entry_type"] == "CREDIT" else -amt
    for cur, (wal, liab) in net.items():
        if wal != liab:
            v.append({"rule": "S3", "message": f"{cur}: customer wallets change by {wal} but liability 2001 by {liab}"})
    allowed = CATALOGUE.get(transaction_type, None)
    if transaction_type in CATALOGUE and allowed is not None:
        ok = allowed | COMMON
        for ln in lines:
            code, is_system = roles.get(ln["account_id"], (None, None))
            if is_system and code not in ok:
                v.append({"rule": "S5", "message": f"{transaction_type} may not post to system account {code}"})
    return v


def enforce(db, transaction_type: str, lines: list[dict]) -> None:
    m = mode()
    if m == "off":
        return
    roles = _roles(db, [ln["account_id"] for ln in lines])
    violations = check_lines(transaction_type, lines, roles)
    if not violations:
        return
    logger.error(json.dumps({"event": "posting_standard_violation", "transaction_type": transaction_type,
                             "mode": m, "violations": violations}))
    if m == "enforce":
        raise ApiError(500, "POSTING_STANDARD_VIOLATION", "TXN_5001",
                       "The journal does not conform to the posting standard and was not posted.",
                       {"transaction_type": transaction_type, "violations": violations})


def audit_journals(db, limit: int = 100000, include_labelling: bool = False) -> dict:
    """Run S1,S3-S5 over posted history. S2 (narrative/reference labelling) is applied to new postings only: journals
    created before it was enforced (and raw test-funding journals) are counted as legacy_unlabelled, not violations,
    because ledger rows are immutable and cannot be relabelled."""
    rows = db.execute(text("""
        SELECT j.journal_id, j.transaction_type, l.account_id, l.entry_type, l.amount, trim(l.currency), l.narrative,
               l.reference_type, l.metadata
        FROM journal_transactions j JOIN ledger_entries l ON l.journal_id = j.journal_id
        WHERE j.status IN ('POSTED','REVERSED') AND j.transaction_type = ANY(:t)
        ORDER BY j.journal_id, l.chain_position LIMIT :n"""), {"t": list(CATALOGUE), "n": limit}).all()
    roles = _roles(db, [r[2] for r in rows])
    by: dict = {}
    for r in rows:
        by.setdefault((r[0], r[1]), []).append({"account_id": r[2], "entry_type": r[3], "amount": r[4], "currency": r[5],
                                                "narrative": r[6], "reference_type": r[7], "metadata": r[8] or {}})
    bad, per_rule, legacy_unlabelled = [], {}, set()
    for (jid, ttype), lines in by.items():
        for viol in check_lines(ttype, lines, roles):
            if viol["rule"] == "S2" and not include_labelling:
                legacy_unlabelled.add(jid)
                continue
            per_rule[viol["rule"]] = per_rule.get(viol["rule"], 0) + 1
            if len(bad) < 20:
                bad.append({"journal_id": str(jid), "transaction_type": ttype, **viol})
    return {"journals": len(by), "violations": sum(per_rule.values()), "by_rule": per_rule, "first": bad,
            "legacy_unlabelled_journals": len(legacy_unlabelled)}
