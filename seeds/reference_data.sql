-- Sample reference data (idempotent).
INSERT INTO merchants (merchant_id, name, mcc, status) VALUES
    ('MERCH-GROCERY-01', 'Fresh Mart Grocery', '5411', 'ACTIVE'),
    ('MERCH-CAFE-01',    'Blue Door Cafe',     '5814', 'ACTIVE'),
    ('MERCH-SUSPENDED',  'Suspended Store',    '5311', 'SUSPENDED'),
    ('MERCH-GAMBLING',   'Lucky Casino',       '7995', 'ACTIVE')
ON CONFLICT (merchant_id) DO NOTHING;

INSERT INTO billers (biller_id, name, status, convenience_fee) VALUES
    ('BILLER-ELECTRIC-01', 'City Electricity Board', 'ACTIVE', 5.0000),
    ('BILLER-WATER-01',    'Metro Water Works',      'ACTIVE', 0.0000),
    ('BILLER-CLOSED',      'Defunct Telecom',        'CLOSED', 0.0000)
ON CONFLICT (biller_id) DO NOTHING;

INSERT INTO campaigns (code, kind, status, starts_at, ends_at,
                       fixed_amount, per_user_cap, campaign_cap) VALUES
    ('WELCOME100', 'PROMO',    'ACTIVE', '2025-01-01+00', '2099-12-31+00',
        100.0000, NULL, NULL),
    ('FESTIVE-CASHBACK', 'CASHBACK', 'ACTIVE', '2025-01-01+00', '2099-12-31+00',
        NULL, 500.0000, 1000000.0000)
ON CONFLICT (code) DO NOTHING;
