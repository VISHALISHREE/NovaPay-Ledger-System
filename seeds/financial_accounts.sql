INSERT INTO financial_accounts
(account_number, catalog_id, owner_reference, currency, status)
SELECT
    'SYS-' || ac.account_code,
    ac.id,
    'NOVAPAY_SYSTEM',
    ac.currency,
    'ACTIVE'
FROM account_catalog ac
ON CONFLICT (account_number) DO NOTHING;