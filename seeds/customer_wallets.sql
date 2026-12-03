INSERT INTO financial_accounts
(account_number, catalog_id, owner_reference, currency, status)
SELECT
    'WALLET-CUST001-INR',
    id,
    'CUST001',
    'INR',
    'ACTIVE'
FROM account_catalog
WHERE account_code = '1001'
ON CONFLICT (account_number) DO NOTHING;

INSERT INTO financial_accounts
(account_number, catalog_id, owner_reference, currency, status)
SELECT
    'WALLET-CUST002-INR',
    id,
    'CUST002',
    'INR',
    'ACTIVE'
FROM account_catalog
WHERE account_code = '1001'
ON CONFLICT (account_number) DO NOTHING;