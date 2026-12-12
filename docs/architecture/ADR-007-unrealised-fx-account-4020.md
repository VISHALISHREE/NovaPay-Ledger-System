# ADR-007: Account 4020 "Unrealised FX Gain/Loss"

**Status:** Accepted

## Accounting treatment (verified against IAS 21 / Ind AS 21)
Exchange differences on *monetary* items (foreign-currency wallets, FX holding
balances, receivables/payables) arising on revaluation at the closing rate are
recognised in **profit or loss** — not in OCI and not in equity directly
(IAS 21 para 28; Ind AS 21 equivalent). Hence 4020 is a P&L account, not a
balance-sheet reserve.

## Classification and sign convention
* Type **REVENUE**, sub-type *Non-Operating Income* (it is not core operating
  revenue, so it must be presented separately from 4001/4002/4003/4010).
* A **gain is a credit** to 4020; a **loss is a debit** to 4020. The account can
  therefore carry a debit balance in a loss period; the Income Statement reports
  it as a net line "Net unrealised FX gain/(loss)" within other income/expense.
  An EXPENSE classification was rejected because it would invert the usual
  presentation of a net item that is gain-positive.

## Entries (nightly revaluation batch, spec A3.3)
For a foreign-currency monetary *asset* revalued upward by D (functional-currency
terms): Dr 1050 FX Conversion Holding D / Cr 4020 D. Downward: Dr 4020 D / Cr
1050 D. (Liability revaluation is the mirror image.) Each journal balances in
the functional currency; per-currency balancing is preserved because the
revaluation lines are expressed in INR.

## Realised vs unrealised
On settlement (FX conversion, type 15) the previously recognised unrealised
amount is reversed through 4020 and the realised result is booked to 4003/5010,
so the same movement is never counted twice.

## Rollback
Account rows are additive (migration 007). Removal is only possible while no
`financial_accounts`/ledger rows reference the catalog entry.

> **Update (Phase 1):** the *realised* result is now booked automatically: every foreign->INR conversion triggers a follow-on `FX_REALISED_PL` journal (weighted-average cost, `services/fx_realised.py`), and the nightly revaluation can be POSTED by the scheduler job `fx_revaluation_posting` (LIVE mode). Unrealised amounts already booked are not reversed per conversion; the next revaluation re-targets the position.
