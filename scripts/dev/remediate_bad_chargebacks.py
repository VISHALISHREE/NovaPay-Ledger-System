"""One-off remediation (novapay_test only).

An earlier build of the CHARGEBACK handler credited the wrong account. The
ledger is immutable, so the faulty journals are corrected the sanctioned way:
by posting full reversals through reversal_service. Idempotent (fixed keys).
Run:  python scripts/dev/remediate_bad_chargebacks.py   (needs DATABASE_URL)
"""

import sys
from sqlalchemy import text

sys.path.insert(0, "backend")
from app.database import SessionLocal
from app.services.reversal_service import reverse_transaction

db = SessionLocal()
try:
    bad = db.execute(text("""
        SELECT j.journal_id FROM journal_transactions j
        WHERE j.transaction_type = 'CHARGEBACK' AND j.status = 'POSTED'
          AND NOT EXISTS (SELECT 1 FROM ledger_entries l
                          JOIN financial_accounts a ON a.id = l.account_id
                          WHERE l.journal_id = j.journal_id
                            AND a.owner_reference <> 'NOVAPAY_SYSTEM')
          AND NOT EXISTS (SELECT 1 FROM journal_transactions r
                          WHERE r.transaction_type = 'REVERSAL'
                            AND r.reference_id = j.journal_id)
    """)).scalars().all()
    print(f"{len(bad)} faulty chargeback journal(s) to reverse")
    for journal_id in bad:
        result = reverse_transaction(
            db, journal_id, f"REMEDIATE-CHARGEBACK-BUG-{journal_id}",
            "ADMIN:remediation", "Chargeback handler credited a system account")
        print(journal_id, "->", result["status"])
finally:
    db.close()
