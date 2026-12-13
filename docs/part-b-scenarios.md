# Part B scenario walkthroughs (spec B6) - design and how to run them

All four scenarios are implemented in code and tested (`tests/integration/test_settlement_phase1.py`, `test_remittance_phase1.py`,
`test_partb_scenarios_phase1.py`). Every money movement goes through the ordinary transaction pipeline (account locks, balance rules,
idempotency, hash chain), so each journal balances per currency and is immutable.

## Scenario 1 - End-of-day settlement run

`POST /api/v1/settlements/runs {"run_date": "YYYY-MM-DD"}` (administrative actor). Idempotent per date.

1. **Aggregate** every un-settled, un-reversed merchant payment by merchant and currency, and every un-settled chargeback / refund against a
   merchant's payments (even a payment settled on an earlier day).
2. **Position** per merchant/currency: gross G, returns C, payable P = G - C, platform fee F = 0.5 % x G (`NOVAPAY_SETTLEMENT_FEE_RATE`),
   GST T = 18 % x F (`NOVAPAY_SETTLEMENT_GST_RATE`), net N = P - F - T.
3. **Journal** (one per merchant/currency, balanced, with a settlement reference `SETL-YYYYMMDD-<hash>`):

   | Line | Account | Side | Amount |
   |---|---|---|---|
   | Merchant payable settled | 2002 | Dr | P |
   | Settlement funds collected | 1040 | Dr | P |
   | Settlement pending released | 1010 | Cr | P |
   | **Merchant bank transfer (outgoing)** | 1040 | Cr | N |
   | **Platform transaction fee deducted** | 4001 | Cr | F |
   | **GST deducted** (separate line) | 2020 | Cr | T |

   The specification prints "Debit Merchant Settlement (Pending) / Credit Merchant Bank Transfer (Outgoing)". In this chart of accounts 1010 is the
   *pending* settlement asset created when a customer pays (Dr 1010 / Cr 2002), so settling means releasing it (Cr 1010), clearing the payable
   (Dr 2002), and paying out through the bank-clearing account (Cr 1040 for the net); the fee and GST are the remaining credits. The pair
   "Dr 2002 / Cr 1040" of the PDF is therefore present, with the missing asset side made explicit.
4. **Trial balance BEFORE and AFTER** the run is generated and stored on the run; both must balance (otherwise the run is FAILED and a CRITICAL alert is raised).
5. **Settlement report** (`GET /settlements/runs/{id}`, `.../report.csv`): merchant name, gross, fee deducted, GST, net settlement, settlement reference,
   plus returns netted and status.
6. **Chargebacks** (Merchant ABC: 3 chargebacks totalling INR 8,500) are netted from the payable. **Negative net**: nothing is paid; the line is
   `CARRIED_FORWARD`, the items stay un-settled, and the next day's run includes them (`settlement_items` records only settled journals, UNIQUE per journal,
   so nothing is ever settled twice).
7. The payout calls the **bank-transfer API behind its circuit breaker** inside the posting transaction: if the bank is down the merchant's settlement rolls back (503) and the
   run fails without settling anything.

## Scenario 2 - Multi-currency P2P with regulatory limits (type 24 `P2P_TRANSFER_INTERNATIONAL`)

Rahul (INR wallet, Tier 2) sends USD 250 to Sarah (USD wallet). Set the profile with `PUT /customers/{owner}/profile {"kyc_verified": true, "kyc_tier": 2}`.

| Check / step | Rule |
|---|---|
| KYC | verified profile, tier >= 2 (`KYC_REQUIRED`, `KYC_TIER_INSUFFICIENT`) |
| Limits | Tier 2: USD 500 / month, USD 2,500 / financial year (1 April - 31 March); national LRS cap USD 250,000 / year (`LRS_MONTHLY_LIMIT_EXCEEDED`, `LRS_ANNUAL_LIMIT_EXCEEDED`); reversed remittances free their quota |
| Rate | current USD/INR snapshot inside its validity window (stale refused; guarded cached fallback with warning + wider spread) |
| Amount | INR to debit = 250 x rate + 0.5 % markup + INR 50 fee + TCS; balance must cover it (checked atomically under the wallet lock) |
| TCS | 5 % on the part of the financial year's remittances above INR 7 lakh (`NOVAPAY_TCS_LRS_*`) |
| Journal | principal at the snapshot rate through 1050 (INR and USD each balance), markup -> 4003, fee -> 4001, TCS -> 2020 |
| Counter | `lrs_transfers` (metadata, not a ledger entry); `GET /customers/{owner}/lrs` |
| Receipt | FEMA remittance receipt `FEMA-<FY>-<id>` (`GET /remittances/{journal}/receipt`): remitter, beneficiary, purpose code, rate and snapshot, INR equivalent, markup, fee, TCS, LRS utilisation before/after, declaration; stored immutably with its SHA-256 |

The PDF's journal lists "Debit TCS Payable (INR)". Tax collected from the customer is a liability owed to the government: it is **credited** to 2020 and the customer is debited, which is what keeps the journal balanced.

## Scenario 3 - Loan EMI with overdue penalty and partial prepayment

`POST /transactions` type `LOAN_EMI_PAYMENT` with `"pay_overdue": true, "prepayment": "50000"`. The loan is still derived from its disbursement journal (no mutable table).

1. Every installment due on or before `payment_date` and unpaid is paid in order; interest_k = outstanding x rate / 12; principal_k = EMI - interest_k (the last installment clears the balance).
2. Penalty_k = EMI x 2 % p.a. (`NOVAPAY_LOAN_PENALTY_ANNUAL_RATE`) x days overdue / 365 - simple interest on the overdue EMI.
3. Ledger lines, in the order of application **(a) penalty interest -> 4002, (b) regular interest -> 4002, (c) principal -> 1020, then the prepayment -> 1020**, each separate; the wallet is debited by the total.
4. The prepayment reduces the principal and the **EMI is recomputed** for the remaining tenure; the immutable EMI line records `outstanding_after`, `remaining_tenure`, `revised_emi`, `next_emi_date`, and a per-installment breakdown.
5. `GET /loans/{loan_id}`: outstanding balance, EMI in force vs original, installments paid, remaining tenure, next EMI date, overdue count.

## Scenario 4 - Account closure with outstanding obligations

`POST /account-closures` (owner or admin) -> `POST /account-closures/{id}/advance` (repeat until COMPLETED).

1. **Block**: all the owner's wallets become `CLOSING`; the posting gate (`CLOSING_PERMITTED_TYPES`) allows only FX conversion, points redemption, refund settlement and the sweep.
2. **Pending merchant refund**: closure waits (`WAITING_REFUND`) until the refund is settled (`POST /pending-refunds/{id}/settle`, posts a normal refund) or cancelled (`/cancel`, the merchant agrees).
3. **Convert** the USD balance to INR at the current snapshot (type 15, idempotent key derived from the closure id).
4. **Redeem** all points (2,340 x INR 0.25 = INR 585).
5. **Sweep** (type 20): INR wallet debited to zero, paid to the nominated bank account through the bank-transfer API (breaker); the total payout = wallet + USD conversion + points + refund (12,450 + conversion + 585 + 3,200 in the tested case).
6. All wallets are marked `CLOSED` with `closed_at`. No further entries: refused by the handlers **and** by a database trigger on `ledger_entries`.
7. **Final statement** for the whole lifetime of every wallet, with its SHA-256, regenerated on demand from the immutable ledger.
