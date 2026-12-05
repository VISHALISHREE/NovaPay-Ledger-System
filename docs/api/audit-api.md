# Audit API

Base path `/api/v1`. All audit endpoints require an administrative actor:
`X-User-Id: ADMIN:<name>`.

## GET /audit/verify
Query (optional): `start_date`, `end_date` - ISO date (`2026-12-05`; start =
00:00:00Z, end = 23:59:59.999999Z inclusive) or ISO datetime. Filter field is
the entry's `created_at`. See `docs/architecture/audit.md` for boundary rules.

| Status | Meaning |
|--------|---------|
| 200 | `status: VERIFIED` |
| 409 | `status: FAILED` - body is the full report with exact `failed_positions` |
| 400 | malformed date |
| 422 | `start_date` after `end_date` |
| 401 / 403 | missing header / not an admin |

200/409 body (abridged):
```json
{
  "status": "VERIFIED",
  "scope": {"start": null, "end": null, "filter_field": "created_at",
            "entries_matching_dates": 13108,
            "verified_span": {"from": 1, "to": 13108}, "anchor": null},
  "total_entries": 13108, "ledger_total_entries": 13108,
  "verified_entries": 13108, "failed_checks": 0,
  "last_position": 13108, "last_hash": "...",
  "chain_state_checked": true,
  "verification_formats": {"CANONICAL": 0, "LEGACY_SCALE_2": 0},
  "failed_positions": [], "first_failed_position": null, "errors": []
}
```
A failure entry: `{"type":"HASH_MISMATCH","chain_position":42,"message":"..."}`.

## GET /audit/anomalies
Query: `include_heuristics` (bool, default false).
Returns 200 with `status` `CLEAN` or `ANOMALIES_FOUND`, `counts_by_severity`,
`checks_run`, and `findings` (only triggered checks; each has `check`,
`severity`, `description`, `count`, up to 25 `samples`).

## Request logging
Every API call emits a JSON line on logger `novapay.audit`; responses always
carry `X-Request-ID` (correlate with the log).
