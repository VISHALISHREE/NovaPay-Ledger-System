"""Supporting type 24: multi-currency P2P with regulatory limits (spec B6 scenario 2).

Rahul (INR wallet, KYC verified, Tier 2) sends USD 250 to Sarah (USD wallet, US resident).
  1. KYC tier must allow international transfers (Tier 2: USD 500/month, USD 2,500/year; national LRS cap per financial year)
  2. remaining LRS quota for the financial year is checked from the utilisation counter (excluding reversed remittances)
  3. the current USD/INR rate snapshot must be inside its validity window (cached-rate fallback with a wider spread if the
     provider is down, see fx_service.resolve_rate_ex)
  4. INR to debit = USD amount x rate + FX markup (0.5%) + transfer fee (INR 50) + TCS (5% above INR 7 lakh in the financial year)
  5. sufficient INR balance (enforced atomically while the wallet is locked)
  6. one compound journal; INR and USD each balance on their own:
       INR  Cr Rahul wallet / Dr 2001 / Dr SYS-1001 / Cr 1050 (FX holding, INR)            principal at the snapshot rate
            Cr Rahul wallet / Dr SYS-1001 / Dr 2001 / Cr 4003 (FX revenue)                  FX markup
            Cr Rahul wallet / Dr SYS-1001 / Dr 2001 / Cr 4001 (transfer fee revenue)        transfer fee
            Cr Rahul wallet / Dr SYS-1001 / Dr 2001 / Cr 2020 (TCS collected)               TCS
       USD  Dr Sarah wallet / Cr SYS-1001 / Cr 2001 / Dr 1050 (FX holding, USD)             amount received
  7. the LRS utilisation counter is updated (lrs_transfers: metadata, not a ledger entry)
  8. a FEMA-compliant remittance receipt is generated (remittance_receipts, GET /remittances/{journal_id}/receipt)
The specification prints "Debit TCS Payable"; tax collected from the customer is a LIABILITY owed to the government, so it is
CREDITED to 2020 and the customer's wallet is debited (docs/submission-notes.md records this correction).
"""

import hashlib
import json
from decimal import Decimal

from uuid import UUID

from pydantic import Field
from sqlalchemy import text

from app import config
from app.errors import business_rule, retryable_conflict
from app.services import fx_service, lrs_service
from app.services.transactions.base import Amount, BasePayload, BuiltTransaction, Currency, TransactionHandler, register
from app.services.transactions.common import (
    charge_lines, line, load_wallet, quantize, require_active, require_currency, require_owner, system_account_id, today_utc,
)
from app.utils.uuid7 import uuid7


class InternationalP2PPayload(BasePayload):
    sender_account_id: int
    recipient_account_id: int
    amount: Amount                                  # in the RECIPIENT's currency (e.g. USD 250)
    currency: Currency
    purpose_code: str = Field(pattern=r"^[A-Z0-9]{3,20}$")
    recipient_country: str = Field(pattern=r"^[A-Z]{2}$")
    declaration_accepted: bool                      # FEMA / LRS declaration by the remitter
    rate_snapshot_id: UUID | None = None


def f4(value):
    """Money in receipts is always shown with four decimals."""
    return format(Decimal(value).quantize(Decimal("0.0001")), "f")


class InternationalP2PHandler(TransactionHandler):
    transaction_type = "P2P_TRANSFER_INTERNATIONAL"
    type_number = 24
    title = "Multi-currency P2P (LRS, supporting)"
    payload_model = InternationalP2PPayload

    def _quote(self, db, p, sender, recipient):
        cur = p.currency
        res = fx_service.resolve_rate_ex(db, cur, config.BASE_CURRENCY, p.rate_snapshot_id, allow_fallback=True)
        rate = res["rate"]                                            # INR per 1 unit of the recipient currency
        inr_equiv = quantize(p.amount * rate)
        markup_rate = config.FX_MARKUP_RATE + res["extra_spread"]
        markup = quantize(inr_equiv * markup_rate)
        fee = quantize(config.INTERNATIONAL_TRANSFER_FEE)
        if cur == "USD":
            usd_equiv = p.amount
        else:
            usd_rate = fx_service.resolve_rate_ex(db, "USD", config.BASE_CURRENCY, None, allow_fallback=True)["rate"]
            usd_equiv = quantize(inr_equiv / usd_rate)
        return res, rate, inr_equiv, markup, markup_rate, fee, usd_equiv

    def build(self, db, p, actor):
        if p.sender_account_id == p.recipient_account_id:
            raise business_rule("VALIDATION_ERROR", "TXN_4220", "Sender and recipient must differ.")
        if not p.declaration_accepted:
            raise business_rule("COMPLIANCE_REJECTED", "TXN_4004", "The FEMA / LRS declaration must be accepted by the remitter.")
        if p.recipient_country == "IN":
            raise business_rule("VALIDATION_ERROR", "TXN_4220", "recipient_country must be outside India for an international transfer.")
        sender = load_wallet(db, p.sender_account_id, "Sender account")
        recipient = load_wallet(db, p.recipient_account_id, "Recipient account")
        require_owner(actor, sender)
        require_active(sender, "Sender account")
        require_active(recipient, "Recipient account")
        require_currency(sender, config.BASE_CURRENCY)
        require_currency(recipient, p.currency)
        if p.currency == config.BASE_CURRENCY:
            raise business_rule("VALIDATION_ERROR", "TXN_4220", "An international transfer must be to a foreign-currency wallet.")

        owner = sender.owner_reference
        profile = lrs_service.get_profile(db, owner)
        res, rate, inr_equiv, markup, markup_rate, fee, usd_equiv = self._quote(db, p, sender, recipient)
        if inr_equiv > config.FX_MAX_CONVERSION_INR_EQUIV:
            raise business_rule("LIMIT_EXCEEDED", "TXN_4003", "Transfer exceeds the per-transaction regulatory limit.",
                                {"limit_inr": str(config.FX_MAX_CONVERSION_INR_EQUIV), "inr_equivalent": str(inr_equiv)})
        used = lrs_service.utilisation(db, owner, today_utc())
        left_after = lrs_service.check_eligibility(profile, used, usd_equiv)
        tcs = lrs_service.tcs_for(used["fy_inr"], inr_equiv)
        total = inr_equiv + markup + fee + tcs

        t, inr = self.transaction_type, config.BASE_CURRENCY
        receipt_no = f"FEMA-{used['financial_year']}-{uuid7().hex[:12].upper()}"
        fb = ({"rate_fallback": "true", "rate_warning": res["warning"]} if res["fallback"] else {})
        m = {"rate_snapshot_id": str(res["snapshot"]["snapshot_id"]), "applied_rate": str(rate), "purpose_code": p.purpose_code,
             "receipt_number": receipt_no, **fb}
        entries = [
            line(sender.id, "CREDIT", inr_equiv, inr, "International transfer: principal debited", t, component="FX_SOURCE", **m),
            line(system_account_id(db, "2001", inr), "DEBIT", inr_equiv, inr, "International transfer: customer liability reduced", t, component="FX_SOURCE"),
            line(system_account_id(db, "1001", inr), "DEBIT", inr_equiv, inr, "International transfer: funds to NovaPay", t, component="FX_SOURCE"),
            line(system_account_id(db, "1050", inr), "CREDIT", inr_equiv, inr, "FX holding (INR)", t, component="FX_SOURCE", **m),
            line(recipient.id, "DEBIT", p.amount, p.currency, "International transfer received", t, component="FX_TARGET", **m),
            line(system_account_id(db, "1001", p.currency), "CREDIT", p.amount, p.currency, "International transfer: funds from NovaPay", t, component="FX_TARGET"),
            line(system_account_id(db, "2001", p.currency), "CREDIT", p.amount, p.currency, "International transfer: customer liability increased", t, component="FX_TARGET"),
            line(system_account_id(db, "1050", p.currency), "DEBIT", p.amount, p.currency, "FX holding (foreign currency)", t, component="FX_TARGET", **m),
        ]
        if markup > 0:
            entries += charge_lines(db, sender.id, markup, inr, t, "International transfer", "4003", "FX_MARKUP")
        if fee > 0:
            entries += charge_lines(db, sender.id, fee, inr, t, "International transfer", "4001", "TRANSFER_FEE")
        if tcs > 0:
            entries += charge_lines(db, sender.id, tcs, inr, t, "International transfer", "2020", "TCS")
        ctx = {"owner": owner, "rate": rate, "snapshot_id": res["snapshot"]["snapshot_id"], "snapshot_captured_at": res["snapshot"]["captured_at"],
               "inr_equiv": inr_equiv, "markup": markup, "markup_rate": markup_rate, "fee": fee, "tcs": tcs, "total": total,
               "usd_equiv": usd_equiv, "financial_year": used["financial_year"], "month": used["month"], "receipt_number": receipt_no,
               "used_before_usd": used["fy_usd"], "used_before_inr": used["fy_inr"], "left_after": left_after,
               "warning": res["warning"], "kyc_tier": profile["kyc_tier"], "pan": profile.get("pan")}
        return BuiltTransaction(entries, f"International transfer {p.amount} {p.currency} from wallet {sender.id} to wallet {recipient.id} "
                                         f"(receipt {receipt_no})", context=ctx, extra_lock_ids=[sender.id, recipient.id])

    def check_limits(self, db, p, built):
        # the sender's wallet is locked: recompute from the committed utilisation so two concurrent remittances cannot both pass
        sender = load_wallet(db, p.sender_account_id, "Sender account")
        c = built.context
        used = lrs_service.utilisation(db, c["owner"], today_utc())
        if used["fy_usd"] != c["used_before_usd"] or used["fy_inr"] != c["used_before_inr"]:
            # another remittance of this customer committed meanwhile: it may now exceed a limit (raises), or change the TCS
            lrs_service.check_eligibility(lrs_service.get_profile(db, c["owner"]), used, c["usd_equiv"])
            if lrs_service.tcs_for(used["fy_inr"], c["inr_equiv"]) != c["tcs"]:
                raise retryable_conflict("LRS utilisation changed during processing; retry.")

    def finalize(self, db, p, built, journal_id):
        c = built.context
        db.execute(text("""
            INSERT INTO lrs_transfers (owner_reference, journal_id, financial_year, month_key, currency, foreign_amount,
                                       usd_equivalent, inr_amount, tcs_amount, purpose_code)
            VALUES (:o, :j, :fy, :mk, :c, :fa, :u, :i, :t, :p)"""),
                   {"o": c["owner"], "j": journal_id, "fy": c["financial_year"], "mk": c["month"], "c": p.currency, "fa": p.amount,
                    "u": c["usd_equiv"], "i": c["inr_equiv"], "t": c["tcs"], "p": p.purpose_code})
        doc = {
            "receipt_number": c["receipt_number"], "document_type": "FEMA remittance receipt (Liberalised Remittance Scheme)",
            "journal_id": str(journal_id),
            "remitter": {"owner_reference": c["owner"], "wallet_id": p.sender_account_id, "kyc_tier": c["kyc_tier"], "pan": c["pan"]},
            "beneficiary": {"wallet_id": p.recipient_account_id, "country": p.recipient_country},
            "remittance": {"amount": f4(p.amount), "currency": p.currency, "purpose_code": p.purpose_code,
                           "scheme": "LRS", "legal_basis": "Foreign Exchange Management Act, 1999; RBI Liberalised Remittance Scheme",
                           "declaration": "The remitter has declared that the remittance is for the stated purpose and within the LRS limit."},
            "conversion": {"rate_inr_per_unit": str(c["rate"]), "rate_snapshot_id": str(c["snapshot_id"]),
                           "rate_captured_at": c["snapshot_captured_at"].isoformat(), "inr_equivalent": f4(c["inr_equiv"]),
                           "fx_markup": f4(c["markup"]), "fx_markup_rate": str(c["markup_rate"]),
                           "transfer_fee_inr": f4(c["fee"]), "tcs_inr": f4(c["tcs"]),
                           "total_debited_inr": f4(c["total"]), "warning": c["warning"]},
            "lrs": {"financial_year": c["financial_year"], "usd_equivalent": f4(c["usd_equiv"]),
                    "utilised_before_usd": f4(c["used_before_usd"]),
                    "utilised_after_usd": f4(c["used_before_usd"] + c["usd_equiv"]),
                    "annual_cap_usd": str(config.LRS_ANNUAL_CAP_USD),
                    "remaining_month_usd_after": f4(c["left_after"]["monthly_usd"]),
                    "remaining_year_usd_after": f4(c["left_after"]["annual_usd"]),
                    "tcs_rate": str(config.TCS_LRS_RATE), "tcs_threshold_inr": str(config.TCS_LRS_THRESHOLD_INR)},
        }
        issued = db.execute(text("SELECT clock_timestamp()")).scalar_one()
        doc["issued_at"] = issued.isoformat()
        digest = hashlib.sha256(json.dumps(doc, sort_keys=True, default=str).encode()).hexdigest()
        db.execute(text("""INSERT INTO remittance_receipts (receipt_number, journal_id, owner_reference, document, document_sha256)
                           VALUES (:n, :j, :o, CAST(:d AS jsonb), :h)"""),
                   {"n": c["receipt_number"], "j": journal_id, "o": c["owner"], "d": json.dumps(doc, default=str), "h": digest})


register(InternationalP2PHandler())
