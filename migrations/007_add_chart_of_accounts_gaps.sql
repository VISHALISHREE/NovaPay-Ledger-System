-- 007: additive Chart of Accounts entries required by the spec's
-- transaction patterns (A3.2, A3.3, A4.2). Existing accounts are untouched.
--
--   1040 Bank Transfer Clearing   types 1, 3, 20 ("Credit: Bank Transfer")
--   1050 FX Conversion Holding    type 15 (multi-currency holding lines;
--                                 USD/EUR/... holding *financial accounts*
--                                 reference this catalog row with their own
--                                 currency)
--   2030 Loan Liability           type 13 ("Credit: Loan Liability")
--   2040 Rewards Liability        type 19 ("Debit: Rewards Liability")
--   4020 Unrealised FX Gain/Loss  A3.3 revaluation batch (credit = gain,
--                                 debit = loss)
--
-- System financial_accounts for these rows are created by the idempotent seed
-- (seeds/financial_accounts.sql), NOT here, so that account IDs on a clean
-- database stay identical to the historical database.
--
-- Safe to re-run (ON CONFLICT DO NOTHING).
--
-- Rollback (only while no financial_accounts / ledger_entries reference them):
--   DELETE FROM account_catalog
--   WHERE account_code IN ('1040','1050','2030','2040','4020')
--     AND NOT EXISTS (SELECT 1 FROM financial_accounts fa
--                     WHERE fa.catalog_id = account_catalog.id);

BEGIN;

INSERT INTO account_catalog
    (account_code, account_name, account_type, sub_type, currency)
VALUES
    ('1040', 'Bank Transfer Clearing',
     'ASSET', 'Current Asset', 'INR'),
    ('1050', 'FX Conversion Holding',
     'ASSET', 'Current Asset', 'INR'),
    ('2030', 'Loan Liability',
     'LIABILITY', 'Non-Current Liability', 'INR'),
    ('2040', 'Rewards Liability',
     'LIABILITY', 'Current Liability', 'INR'),
    ('4020', 'Unrealised FX Gain/Loss',
     'REVENUE', 'Non-Operating Income', 'INR')
ON CONFLICT (account_code) DO NOTHING;

COMMIT;
