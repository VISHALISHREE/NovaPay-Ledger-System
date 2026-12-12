-- 034: contra account types (spec A1.1 "Contra Asset (e.g., Allowance for Doubtful Accounts)" and "Contra Revenue (e.g., Sales
-- Returns)"; A1.2 "a minimum of 10 distinct account types").
--
-- The Chart of Accounts had 5 account types (9 type/sub-type pairs). This adds the two contra types the specification's account-type
-- table lists, so there are 7 account types and 11 distinct (type, sub-type) classifications:
--   CONTRA_ASSET    credit-normal, REDUCES assets        1090 Allowance for Doubtful Accounts
--   CONTRA_REVENUE  debit-normal,  REDUCES revenue       4090 Sales Returns and Refunds
-- (plus the system financial accounts SYS-1090 / SYS-4090). Reports treat them correctly: the balance sheet subtracts contra assets
-- from assets, the income statement subtracts contra revenue from revenue, the trial balance shows each on its normal side.
-- No existing account, ledger row, hash or chain position is touched; no transaction handler posts to them automatically.
--
-- Rollback (only while nothing references the new accounts): DELETE FROM financial_accounts WHERE account_number IN ('SYS-1090','SYS-4090');
-- DELETE FROM account_catalog WHERE account_code IN ('1090','4090'); restore the original 5-value CHECK constraint.

SET LOCAL lock_timeout = '5s';

ALTER TABLE account_catalog DROP CONSTRAINT account_catalog_account_type_check;
ALTER TABLE account_catalog ADD CONSTRAINT account_catalog_account_type_check
    CHECK (account_type IN ('ASSET', 'LIABILITY', 'EQUITY', 'REVENUE', 'EXPENSE', 'CONTRA_ASSET', 'CONTRA_REVENUE')) NOT VALID;
ALTER TABLE account_catalog VALIDATE CONSTRAINT account_catalog_account_type_check;

INSERT INTO account_catalog (account_code, account_name, account_type, sub_type, currency) VALUES
    ('1090', 'Allowance for Doubtful Accounts', 'CONTRA_ASSET', 'Contra Asset', 'INR'),
    ('4090', 'Sales Returns and Refunds', 'CONTRA_REVENUE', 'Contra Revenue', 'INR')
ON CONFLICT (account_code) DO NOTHING;

INSERT INTO financial_accounts (account_number, catalog_id, owner_reference, currency, status)
SELECT 'SYS-' || ac.account_code, ac.id, 'NOVAPAY_SYSTEM', ac.currency, 'ACTIVE'
FROM account_catalog ac WHERE ac.account_code IN ('1090', '4090')
ON CONFLICT (account_number) DO NOTHING;
