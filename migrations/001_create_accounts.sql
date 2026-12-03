BEGIN;

-- 1. CHART OF ACCOUNTS

CREATE TABLE IF NOT EXISTS account_catalog (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,

    account_code VARCHAR(10) UNIQUE NOT NULL,

    account_name VARCHAR(100) NOT NULL,

    account_type VARCHAR(20) NOT NULL
        CHECK (
            account_type IN (
                'ASSET',
                'LIABILITY',
                'EQUITY',
                'REVENUE',
                'EXPENSE'
            )
        ),

    sub_type VARCHAR(50),

    currency CHAR(3) NOT NULL,

    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);


-- 2. CUSTOMER FINANCIAL ACCOUNTS

CREATE TABLE IF NOT EXISTS financial_accounts (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,

    account_number VARCHAR(30) UNIQUE NOT NULL,

    catalog_id BIGINT NOT NULL
        REFERENCES account_catalog(id),

    owner_reference VARCHAR(100),

    currency CHAR(3) NOT NULL,

    status VARCHAR(20) NOT NULL DEFAULT 'ACTIVE'
        CHECK (
            status IN ('ACTIVE', 'FROZEN', 'CLOSED')
        ),

    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);


-- 3. INSERT CHART OF ACCOUNTS

INSERT INTO account_catalog
(account_code, account_name, account_type, sub_type, currency)
VALUES

('1001', 'Customer Wallet - Primary',
 'ASSET', 'Current Asset', 'INR'),

('1002', 'Customer Wallet - USD Holdings',
 'ASSET', 'Current Asset', 'USD'),

('1003', 'Customer Wallet - EUR Holdings',
 'ASSET', 'Current Asset', 'EUR'),

('1010', 'Merchant Settlement - Pending',
 'ASSET', 'Current Asset', 'INR'),

('1020', 'Loan Receivable - Personal',
 'ASSET', 'Non-Current Asset', 'INR'),

('1030', 'Interest Receivable - Accrued',
 'ASSET', 'Current Asset', 'INR'),

('2001', 'Customer Deposit Liability',
 'LIABILITY', 'Current Liability', 'INR'),

('2002', 'Merchant Payable - Pending',
 'LIABILITY', 'Current Liability', 'INR'),

('2010', 'Interest Payable - Savings',
 'LIABILITY', 'Current Liability', 'INR'),

('2020', 'Tax Collected at Source',
 'LIABILITY', 'Current Liability', 'INR'),

('3001', 'Retained Earnings',
 'EQUITY', 'Retained Earnings', 'INR'),

('4001', 'Transaction Fee Revenue',
 'REVENUE', 'Operating Revenue', 'INR'),

('4002', 'Interest Income - Loans',
 'REVENUE', 'Operating Revenue', 'INR'),

('4003', 'FX Conversion Revenue',
 'REVENUE', 'Operating Revenue', 'INR'),

('4010', 'Interchange Revenue',
 'REVENUE', 'Operating Revenue', 'INR'),

('5001', 'Payment Gateway Fees',
 'EXPENSE', 'Operating Expense', 'INR'),

('5002', 'Cashback Expense',
 'EXPENSE', 'Marketing Expense', 'INR'),

('5003', 'Interest Expense - Savings',
 'EXPENSE', 'Operating Expense', 'INR'),

('5010', 'FX Conversion Cost',
 'EXPENSE', 'Operating Expense', 'INR')

ON CONFLICT (account_code) DO NOTHING;

COMMIT;