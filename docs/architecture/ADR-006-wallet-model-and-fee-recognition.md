# ADR-006: Wallet-as-ASSET model, transfer direction and fee recognition

**Status:** Accepted (project rule: Customer Wallet stays ASSET)

## Model
A customer wallet is an ASSET sub-account (cash attributable to one customer).
`2001 Customer Deposit Liability` is the matching aggregate obligation.
* Deposit: Dr wallet / Cr 2001 (asset +, liability +).
* Withdrawal: Dr 2001 / Cr wallet.
* P2P: Cr sender wallet / Dr recipient wallet (asset moves; liability unchanged).
  The spec text "Debit: Wallet A / Credit: Wallet B" would *increase* the sender
  under an asset classification; this is listed in `docs/submission-notes.md`.

## Fees charged to a wallet
A wallet credit alone cannot recognise revenue (revenue is a credit, so some
account must be debited). Treating the wallet as an asset, a fee F is booked as
four lines: Cr customer wallet F, Dr NovaPay's own wallet (SYS-1001) F — the
cash attribution moves to NovaPay — then Dr 2001 F / Cr 4001 F — the obligation
to the customer shrinks and revenue is recognised.
Net: assets 0, liabilities -F, equity +F, so **A = L + E holds**. The same helper
(`fee_recognition_lines`) is reused by every fee-bearing type.

## Spec patterns that are not self-balancing
A5.1 prints the fee on a merchant payment as a *debit* to Transaction Fee
Revenue (reducing revenue). The reversal rows are consistent with that, but
revenue is credit-normal; we follow the corrected treatment above and flag it.
