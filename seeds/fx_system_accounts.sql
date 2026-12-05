-- Per-currency NovaPay system accounts (USD, EUR) mirroring the INR set, so
-- every currency has its own 1001 own-funds, 2001 liability, 1050 FX position
-- and revenue/expense accounts and balances independently. Idempotent.
INSERT INTO financial_accounts
    (account_number, catalog_id, owner_reference, currency, status)
SELECT 'SYS-' || ac.account_code || '-' || c.cur, ac.id, 'NOVAPAY_SYSTEM',
       c.cur, 'ACTIVE'
FROM account_catalog ac
CROSS JOIN (VALUES ('USD'), ('EUR')) AS c(cur)
WHERE ac.account_code NOT IN ('1002', '1003')
ON CONFLICT (account_number) DO NOTHING;
