"""Types 10, 11, 12, 19 and 21: monthly fee, cashback, promo, rewards.

Spec prints "Debit: Expense / Credit: Wallet" for cashback/promo/rewards, which
would shrink an ASSET wallet. We use credit_to_wallet_lines (ADR-006):
Dr wallet / Cr SYS-1001 / Dr <expense or liability> / Cr 2001.
"""

import re
from datetime import datetime, timezone
from decimal import Decimal

from pydantic import Field

from app import config
from app.errors import ApiError, business_rule, not_found
from app.services.transactions.base import (
    Amount, BasePayload, BuiltTransaction, Currency, TransactionHandler,
    register,
)
from app.services.transactions.common import (
    advisory_lock, balance_as_of, charge_lines, credit_to_wallet_lines,
    end_of_day, fetch_one, ledger_count, ledger_sum, line, load_wallet,
    quantize, require_active, require_currency, require_privileged,
    system_account_id,
)
from sqlalchemy import text

MONTH_RE = r"^\d{4}-(0[1-9]|1[0-2])$"


# ----------------------------------------------------------- 10 monthly fee

class MonthlyFeePayload(BasePayload):
    account_id: int
    billing_month: str = Field(pattern=MONTH_RE)


class MonthlyFeeHandler(TransactionHandler):
    transaction_type = "MONTHLY_MAINTENANCE_FEE"
    type_number = 10
    title = "Fee Deduction (Monthly Maintenance)"
    payload_model = MonthlyFeePayload

    def build(self, db, p, actor):
        wallet = load_wallet(db, p.account_id)
        require_active(wallet)
        cur = wallet.currency.strip()

        year, month = (int(x) for x in p.billing_month.split("-"))
        nxt = (year + month // 12, month % 12 + 1)
        month_end = datetime(nxt[0], nxt[1], 1, tzinfo=timezone.utc)
        as_of = min(month_end, datetime.now(timezone.utc))

        balance = balance_as_of(db, wallet.id, as_of)
        if balance >= config.MAINTENANCE_FEE_WAIVER_BALANCE:
            raise business_rule(
                "FEE_WAIVED", "TXN_4020",
                "Account maintains the waiver balance; no fee is due.",
                {"balance": str(balance),
                 "waiver_balance": str(config.MAINTENANCE_FEE_WAIVER_BALANCE)})

        fee = quantize(config.MONTHLY_MAINTENANCE_FEE)
        if fee <= 0:
            raise business_rule("FEE_WAIVED", "TXN_4020",
                                "No maintenance fee is configured.")

        entries = charge_lines(
            db, wallet.id, fee, cur, self.transaction_type,
            f"Maintenance fee {p.billing_month}", "4001", "MAINTENANCE_FEE")
        for e in entries:
            e["metadata"]["billing_month"] = p.billing_month
            e["metadata"]["customer_account_id"] = str(wallet.id)
        return BuiltTransaction(
            entries, f"Maintenance fee {p.billing_month} for wallet {wallet.id}",
            extra_lock_ids=[wallet.id])

    def check_limits(self, db, p, built):
        if ledger_count(db, tx_types=[self.transaction_type],
                        meta={"customer_account_id": p.account_id,
                              "billing_month": p.billing_month},
                        exclude_reversed=True):
            raise business_rule("ALREADY_BILLED", "TXN_4021",
                                f"{p.billing_month} was already billed.")


# ------------------------------------------------ 11 cashback / 12 promo

def _load_campaign(db, code, kind, currency):
    campaign = fetch_one(db, "SELECT * FROM campaigns WHERE code = :c", c=code)
    if campaign is None or campaign["kind"] != kind:
        raise not_found("CAMPAIGN_NOT_FOUND",
                        f"{kind.title()} campaign {code} does not exist.",
                        {"code": code})
    now = datetime.now(timezone.utc)
    if (campaign["status"] != "ACTIVE" or now < campaign["starts_at"]
            or now >= campaign["ends_at"]):
        raise business_rule("CAMPAIGN_NOT_ACTIVE", "TXN_4022",
                            f"Campaign {code} is not active.", {"code": code})
    if campaign["currency"].strip() != currency:
        raise business_rule("ACCOUNT_INVALID", "TXN_4002",
                            f"Campaign {code} pays in {campaign['currency']}.")
    return campaign


def _check_caps(db, campaign, tx_type, wallet_id, amount):
    advisory_lock(db, f"campaign:{campaign['code']}")
    meta = {"campaign_code": campaign["code"]}
    if campaign["per_user_cap"] is not None:
        used = ledger_sum(db, account_id=wallet_id, entry_type="DEBIT",
                          tx_types=[tx_type], meta=meta, exclude_reversed=True)
        if used + amount > campaign["per_user_cap"]:
            raise business_rule(
                "CAP_EXCEEDED", "TXN_4023",
                "Per-user campaign cap would be exceeded.",
                {"cap": str(campaign["per_user_cap"]), "used": str(used)})
    if campaign["campaign_cap"] is not None:
        # Each campaign journal has exactly one 5002 expense DEBIT, so summing
        # that line counts every payout once.
        total = ledger_sum(
            db, account_id=system_account_id(
                db, "5002", campaign["currency"].strip()),
            entry_type="DEBIT", tx_types=[tx_type], meta=meta,
            exclude_reversed=True)
        if total + amount > campaign["campaign_cap"]:
            raise business_rule("CAP_EXCEEDED", "TXN_4023",
                                "Campaign budget would be exceeded.",
                                {"cap": str(campaign["campaign_cap"])})


class CashbackPayload(BasePayload):
    account_id: int
    campaign_code: str = Field(min_length=1, max_length=40)
    amount: Amount
    currency: Currency


class CashbackHandler(TransactionHandler):
    transaction_type = "CASHBACK_CREDIT"
    type_number = 11
    title = "Cashback Credit"
    payload_model = CashbackPayload

    def build(self, db, p, actor):
        require_privileged(actor, "Cashback credit")
        _load_campaign(db, p.campaign_code, "CASHBACK", p.currency)
        wallet = load_wallet(db, p.account_id)
        require_active(wallet)
        require_currency(wallet, p.currency)
        entries = credit_to_wallet_lines(
            db, wallet.id, p.amount, p.currency, self.transaction_type,
            f"Cashback {p.campaign_code}", "5002", "CASHBACK",
            campaign_code=p.campaign_code)
        return BuiltTransaction(
            entries, f"Cashback {p.campaign_code} to wallet {wallet.id}")

    def check_limits(self, db, p, built):
        campaign = _load_campaign(db, p.campaign_code, "CASHBACK", p.currency)
        _check_caps(db, campaign, self.transaction_type, p.account_id, p.amount)


class PromoPayload(BasePayload):
    account_id: int
    promo_code: str = Field(min_length=1, max_length=40)
    currency: Currency


class PromoHandler(TransactionHandler):
    transaction_type = "PROMOTIONAL_CREDIT"
    type_number = 12
    title = "Promotional Credit"
    payload_model = PromoPayload

    def build(self, db, p, actor):
        campaign = _load_campaign(db, p.promo_code, "PROMO", p.currency)
        if campaign["fixed_amount"] is None:
            raise business_rule("CAMPAIGN_NOT_ACTIVE", "TXN_4022",
                                "Promo has no configured amount.")
        wallet = load_wallet(db, p.account_id)
        require_active(wallet)
        require_currency(wallet, p.currency)
        amount = campaign["fixed_amount"]
        entries = credit_to_wallet_lines(
            db, wallet.id, amount, p.currency, self.transaction_type,
            f"Promo {p.promo_code}", "5002", "PROMO",
            campaign_code=p.promo_code)
        return BuiltTransaction(
            entries, f"Promotional credit {p.promo_code} to wallet {wallet.id}",
            context={"amount": str(amount)})

    def check_limits(self, db, p, built):
        campaign = _load_campaign(db, p.promo_code, "PROMO", p.currency)
        advisory_lock(db, f"campaign:{p.promo_code}")
        if ledger_count(db, account_id=p.account_id, entry_type="DEBIT",
                        tx_types=[self.transaction_type],
                        meta={"campaign_code": p.promo_code},
                        exclude_reversed=True):
            raise business_rule("PROMO_ALREADY_USED", "TXN_4024",
                                f"Promo {p.promo_code} was already redeemed.")
        _check_caps(db, campaign, self.transaction_type, p.account_id,
                    Decimal(built.context["amount"]))


# ------------------------------------------------------ 19 reward points

def points_balance(db, wallet_id: int) -> int:
    return int(db.execute(text(
        "SELECT COALESCE(SUM(points), 0) FROM reward_points_ledger "
        "WHERE account_id = :a"), {"a": wallet_id}).scalar_one())


class RedemptionPayload(BasePayload):
    account_id: int
    points: int = Field(gt=0)


class RewardRedemptionHandler(TransactionHandler):
    transaction_type = "REWARD_POINTS_REDEMPTION"
    type_number = 19
    title = "Reward Points Redemption"
    payload_model = RedemptionPayload

    def build(self, db, p, actor):
        if p.points < config.MIN_REDEMPTION_POINTS:
            raise business_rule(
                "BELOW_MINIMUM_REDEMPTION", "TXN_4025",
                f"Minimum redemption is {config.MIN_REDEMPTION_POINTS} points.")
        wallet = load_wallet(db, p.account_id)
        require_active(wallet, allow_closing=True)                       # closure redeems all points (scenario 4)
        from app.services.transactions.common import require_owner
        require_owner(actor, wallet)
        cur = wallet.currency.strip()
        value = quantize(Decimal(p.points) * config.REWARD_POINT_VALUE)
        entries = credit_to_wallet_lines(
            db, wallet.id, value, cur, self.transaction_type,
            "Rewards redemption", "2040", "REDEMPTION",
            points=p.points, customer_account_id=str(wallet.id))
        return BuiltTransaction(
            entries, f"Redeem {p.points} points for wallet {wallet.id}",
            context={"value": str(value)})

    def check_limits(self, db, p, built):
        balance = points_balance(db, p.account_id)
        if balance < p.points:
            raise business_rule(
                "INSUFFICIENT_POINTS", "TXN_4026",
                "Not enough reward points.",
                {"available_points": balance, "requested_points": p.points})

    def finalize(self, db, p, built, journal_id):
        db.execute(text(
            "INSERT INTO reward_points_ledger (account_id, points, reason, journal_id) "
            "VALUES (:a, :p, 'REDEMPTION', :j)"),
            {"a": p.account_id, "p": -p.points, "j": journal_id})


class GrantPayload(BasePayload):
    account_id: int
    points: int = Field(gt=0)
    reason: str = Field(min_length=1, max_length=100)


class RewardGrantHandler(TransactionHandler):
    """Supporting type (not one of the 20): books the cost of newly earned
    points (Dr 5002 / Cr 2040) so the Rewards Liability is funded."""

    transaction_type = "REWARD_POINTS_GRANT"
    type_number = 21
    title = "Reward Points Grant (supporting)"
    payload_model = GrantPayload

    def build(self, db, p, actor):
        require_privileged(actor, "Reward points grant")
        wallet = load_wallet(db, p.account_id)
        require_active(wallet)
        cur = wallet.currency.strip()
        value = quantize(Decimal(p.points) * config.REWARD_POINT_VALUE)
        t = self.transaction_type
        meta = {"points": p.points, "customer_account_id": str(wallet.id)}
        entries = [
            line(system_account_id(db, "5002", cur), "DEBIT", value, cur,
                 "Cost of reward points earned", t, **meta),
            line(system_account_id(db, "2040", cur), "CREDIT", value, cur,
                 "Rewards liability", t, **meta),
        ]
        # The points row (finalize) references the wallet by FK; lock it with the
        # other accounts, BEFORE the chain lock, to keep one global lock order
        # (found as a deadlock by the Stage 8 stress test).
        return BuiltTransaction(entries, f"Grant {p.points} points: {p.reason}",
                                extra_lock_ids=[wallet.id])

    def finalize(self, db, p, built, journal_id):
        db.execute(text(
            "INSERT INTO reward_points_ledger (account_id, points, reason, journal_id) "
            "VALUES (:a, :p, :r, :j)"),
            {"a": p.account_id, "p": p.points, "r": p.reason, "j": journal_id})


for _h in (MonthlyFeeHandler(), CashbackHandler(), PromoHandler(),
           RewardRedemptionHandler(), RewardGrantHandler()):
    register(_h)
