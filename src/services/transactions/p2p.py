"""Type 4: P2P transfer.

Spec A4.2 prints "Debit: Wallet A / Credit: Wallet B". With wallets classified
as ASSET (project rule) that is inverted: a debit would INCREASE the sender.
Correct treatment used here: Credit sender (asset down), Debit recipient
(asset up). Existing refund logic relies on the same convention.
"""

from src import config
from src.errors import business_rule
from src.services.transactions.base import (
    Amount, BasePayload, BuiltTransaction, Currency, TransactionHandler,
    register,
)
from src.services.transactions.common import (
    check_limit, fee_recognition_lines, line, load_wallet, quantize,
    require_active, require_currency, require_owner,
)


class P2PPayload(BasePayload):
    sender_account_id: int
    recipient_account_id: int
    amount: Amount
    currency: Currency


class P2PTransferHandler(TransactionHandler):
    transaction_type = "P2P_TRANSFER"
    type_number = 4
    title = "P2P Transfer"
    payload_model = P2PPayload

    def build(self, db, p, actor):
        if p.sender_account_id == p.recipient_account_id:
            raise business_rule("VALIDATION_ERROR", "TXN_4220",
                                "Sender and recipient must differ.")

        sender = load_wallet(db, p.sender_account_id, "Sender account")
        recipient = load_wallet(db, p.recipient_account_id, "Recipient account")

        require_owner(actor, sender)
        require_active(sender, "Sender account")
        require_active(recipient, "Recipient account")
        require_currency(sender, p.currency)
        require_currency(recipient, p.currency)
        check_limit(p.amount, config.MAX_P2P_PER_TXN, "Transfer", p.currency)

        t = self.transaction_type
        entries = [
            line(sender.id, "CREDIT", p.amount, p.currency,
                 f"Transfer to wallet {recipient.id}", t),
            line(recipient.id, "DEBIT", p.amount, p.currency,
                 f"Transfer from wallet {sender.id}", t),
        ]

        fee = quantize(p.amount * config.P2P_FEE_RATE)
        if fee > 0:
            entries += fee_recognition_lines(
                sender.id, fee, p.currency, t, db, "P2P transfer")

        return BuiltTransaction(
            entries,
            f"P2P transfer from wallet {sender.id} to wallet {recipient.id}",
            context={"fee": str(fee)},
        )


register(P2PTransferHandler())
