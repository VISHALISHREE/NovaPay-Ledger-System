"""Supporting type 25: one merchant's end-of-day settlement journal (see services/settlement_service.py for the rules)."""

from uuid import UUID

from pydantic import Field
from sqlalchemy import text

from app import integrations
from app.errors import business_rule, retryable_conflict
from app.services import settlement_service as ss
from app.services.transactions.base import BasePayload, BuiltTransaction, Currency, TransactionHandler, register
from app.services.transactions.common import line, require_privileged, system_account_id


class SettlementPayload(BasePayload):
    run_id: UUID
    merchant_id: str = Field(min_length=1, max_length=40)
    currency: Currency


class MerchantSettlementHandler(TransactionHandler):
    transaction_type = "MERCHANT_SETTLEMENT"
    type_number = 25
    title = "Merchant Settlement (supporting)"
    payload_model = SettlementPayload

    def build(self, db, p, actor):
        require_privileged(actor, "Merchant settlement")
        run = db.execute(text("SELECT run_date FROM settlement_runs WHERE run_id = :r"), {"r": p.run_id}).first()
        if run is None:
            raise business_rule("SETTLEMENT_RUN_NOT_FOUND", "TXN_4058", "Settlement run not found.")
        pos = ss.merchant_position(db, p.merchant_id, p.currency)
        if not pos["items"]:
            raise business_rule("NOTHING_TO_SETTLE", "TXN_4059", "The merchant has nothing unsettled.")
        if pos["net"] < 0 or pos["payable"] <= 0:
            raise business_rule("NEGATIVE_NET_SETTLEMENT", "TXN_4056",
                                "Net settlement is negative; carried forward to the next day's settlement.",
                                {"gross": str(pos["gross"]), "returns": str(pos["returns"]), "fee": str(pos["fee"]),
                                 "gst": str(pos["gst"]), "net": str(pos["net"])})
        ref = ss.settlement_reference(run[0], p.run_id, p.merchant_id, p.currency)
        cur, t = p.currency, self.transaction_type
        meta = {"merchant_id": p.merchant_id, "settlement_reference": ref, "run_id": str(p.run_id)}
        entries = [
            line(system_account_id(db, "2002", cur), "DEBIT", pos["payable"], cur, "Merchant payable settled", t, component="PAYABLE", **meta),
            line(system_account_id(db, "1040", cur), "DEBIT", pos["payable"], cur, "Settlement funds collected", t, component="COLLECTION", **meta),
            line(system_account_id(db, "1010", cur), "CREDIT", pos["payable"], cur, "Settlement pending released", t, component="COLLECTION", **meta),
            line(system_account_id(db, "1040", cur), "CREDIT", pos["net"], cur, "Merchant bank transfer (outgoing)", t, component="BANK_TRANSFER", **meta),
        ]
        if pos["fee"] > 0:
            entries.append(line(system_account_id(db, "4001", cur), "CREDIT", pos["fee"], cur, "Platform transaction fee deducted", t,
                                component="SETTLEMENT_FEE", **meta))
        if pos["gst"] > 0:
            entries.append(line(system_account_id(db, "2020", cur), "CREDIT", pos["gst"], cur, "GST deducted", t, component="GST", **meta))
        ctx = {k: pos[k] for k in ("gross", "returns", "payable", "fee", "gst", "net")}
        ctx.update(items=[(i["journal_id"], i["kind"], i["amount"]) for i in pos["items"]], reference=ref)
        return BuiltTransaction(entries, f"Settlement {ref} for merchant {p.merchant_id}", context=ctx)

    def check_limits(self, db, p, built):
        pos = ss.merchant_position(db, p.merchant_id, p.currency)
        if (pos["payable"], pos["net"], len(pos["items"])) != (built.context["payable"], built.context["net"], len(built.context["items"])):
            raise retryable_conflict("Unsettled payments changed during processing; retry.")

    def finalize(self, db, p, built, journal_id):
        c = built.context
        name = db.execute(text("SELECT name FROM merchants WHERE merchant_id = :m"), {"m": p.merchant_id}).scalar()
        line_id = db.execute(text("""
            INSERT INTO settlement_lines (run_id, merchant_id, merchant_name, currency, gross_amount, returns_netted, fee_amount, gst_amount,
                                          net_amount, status, settlement_reference, journal_id)
            VALUES (:r, :m, :n, :c, :g, :ret, :f, :t, :net, 'SETTLED', :ref, :j) RETURNING line_id"""),
                             {"r": p.run_id, "m": p.merchant_id, "n": name, "c": p.currency, "g": c["gross"], "ret": c["returns"],
                              "f": c["fee"], "t": c["gst"], "net": c["net"], "ref": c["reference"], "j": journal_id}).scalar_one()
        for jid, kind, amount in c["items"]:
            db.execute(text("INSERT INTO settlement_items (journal_id, kind, run_id, merchant_id, currency, amount) VALUES (:j, :k, :r, :m, :c, :a)"),
                       {"j": jid, "k": kind, "r": p.run_id, "m": p.merchant_id, "c": p.currency, "a": amount})
        # the payout goes through the bank-transfer API (circuit breaker); if it is down the whole settlement rolls back (503)
        integrations.initiate_bank_transfer(c["reference"], c["net"], p.currency, p.merchant_id)


register(MerchantSettlementHandler())
