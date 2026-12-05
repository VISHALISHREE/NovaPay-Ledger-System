# Incident 006: USD deposit converted at a stale (48-hour-old) rate

**Source:** PDF Part B3 (p.30), Day 6 (p.50). **Status:** implemented and tested.

## The incident (from the card)
A USD deposit was converted at a 48-hour-old rate; the customer received INR 4,200 less than market. Required
response: rate-snapshot validity windows and a stale-rate rejection policy.

## Design response (implemented)
* Rates are immutable rows in `exchange_rate_snapshots` (migration 011) with `valid_from`, `valid_until`, `captured_at`
  and trigger-enforced immutability (`prevent_rate_update/delete`); conversions record the snapshot they used in
  `fx_conversions`.
* `fx_service.snapshot_status` classifies a snapshot as `VALID`, `STALE`, `EXPIRED` or `NOT_YET_VALID`. Staleness is
  `now - captured_at > NOVAPAY_FX_MAX_RATE_AGE_MINUTES` (default **60 minutes**, much stricter than the 48 h in the card).
* Anything but `VALID` is rejected before posting with error `STALE_RATE` (code `TXN_4060`), carrying the snapshot id,
  status and timestamps so the client can refresh and retry.
* Conversions use `Decimal` and a documented 8-decimal rate with the inverse stored explicitly; FX markup and fee are
  separate revenue lines.
* A provider outage opens a circuit breaker (`utils/circuit_breaker.py`) and returns 503 instead of falling back to an old rate.

## Evidence (tests in `test_fx.py`)
`test_stale_rate_rejected`, `test_expired_rate_rejected`, `test_snapshots_are_immutable`,
`test_pinned_snapshot_is_used`, `test_spec_example_usd_100_at_83_42`, `test_inr_to_usd_uses_inverse_rate`,
`test_circuit_breaker_lifecycle`, `test_provider_outage_returns_503`. Sample seed rates (USD, EUR, GBP, JPY against INR)
are in `seeds/exchange_rates.sql` and are labelled `SAMPLE_SEED`.

## Limitations
* There is no live rate feed in this repository: rates are ingested by an administrator via `POST /api/v1/fx/rates`.
  The circuit breaker is only exercised against a simulated provider failure in tests.
* The 60-minute window is a configuration choice, not a regulatory value.
* The scenario's LRS/KYC/TCS checks (PDF p.34-35) are not implemented.
