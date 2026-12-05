-- SAMPLE historical rates (spec Day 6). They are deliberately old, so they are
-- STALE and rejected for conversions (Incident Card 6). Ingest fresh rates via
-- POST /api/v1/fx/rates or scripts/refresh_sample_rates.py. Idempotent.
INSERT INTO exchange_rate_snapshots
    (base_currency, quote_currency, rate, inverse_rate, source,
     captured_at, valid_from, valid_until)
VALUES
    ('USD', 'INR', 83.42150000,  0.01198793, 'SAMPLE_SEED', '2025-03-19 09:00+00', '2025-03-19 09:00+00', '2025-03-19 09:05+00'),
    ('EUR', 'INR', 90.51000000,  0.01104850, 'SAMPLE_SEED', '2025-03-19 09:00+00', '2025-03-19 09:00+00', '2025-03-19 09:05+00'),
    ('GBP', 'INR', 108.12000000, 0.00924899, 'SAMPLE_SEED', '2025-03-19 09:00+00', '2025-03-19 09:00+00', '2025-03-19 09:05+00'),
    ('JPY', 'INR', 0.55800000,   1.79211470, 'SAMPLE_SEED', '2025-03-19 09:00+00', '2025-03-19 09:00+00', '2025-03-19 09:05+00')
ON CONFLICT (base_currency, quote_currency, source, valid_from) DO NOTHING;
