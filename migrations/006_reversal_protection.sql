CREATE UNIQUE INDEX IF NOT EXISTS
    uq_one_posted_reversal_per_original
ON journal_transactions (reference_id)
WHERE transaction_type = 'REVERSAL'
  AND status = 'POSTED';