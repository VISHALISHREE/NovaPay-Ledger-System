# OpenAPI export notes

* `openapi.yaml` is **OpenAPI 3.0.3**, produced from the running API's `GET /openapi.json` (FastAPI 0.115.12, which emits 3.1.0)
  and converted mechanically: `anyOf: [X, {type: null}]` became `X` + `nullable: true` (46 places) and numeric `exclusiveMinimum`
  became `minimum` + `exclusiveMinimum: true` (1 place).
* `openapi.generated-3.1.json` is the **unmodified** FastAPI output (version 0.3.0 of the API, 27 paths, 28 operations).
* Checks performed: every `$ref` (28) resolves, every operation has `responses`, no `type: null` remains, and **`openapi-spec-validator` 0.9.0
  reports `openapi.yaml: OK`** against OpenAPI 3.0 (run in a throwaway `python:3.12-slim` container, since host pip cannot install it; the same tool
  rejects a copy with one `responses` block removed). Rendering in Swagger UI/Editor was not checked.
* The spec is generated from code, so it documents request/response shapes and validation, but **not** the authorization policy per
  endpoint (admin vs owner) or the security scheme; see `docs/security.md` and `docs/api/endpoint-inventory.md` for that.
* Regenerate: `curl http://127.0.0.1:8000/openapi.json` with docs enabled (`NOVAPAY_ENABLE_DOCS=true` or non-production environment).

## Hand-added response schemas (P1 Step 2 Stage 4)
`openapi.yaml` is **no longer a purely mechanical conversion**. FastAPI emits `schema: {}` for the transaction endpoints (the handlers return plain dicts), so
`ErrorResponse`, `JournalEntry` and `JournalResponse` were written by hand from `transaction_executor.render_journal` and `errors.error_body`, and attached to
`POST /transactions`, `POST /transactions/{journal_id}/reversal` (201, 200 replay, error statuses; a 200 replay is also what a retry receives when the original request committed but the server died before recording it, see ADR-008 Decision 4) and `GET /transactions/{journal_id}`. The 422 on those operations now
points at `ErrorResponse` because that is what the application's handlers return (FastAPI's `HTTPValidationError` is not). `openapi.generated-3.1.json` is unchanged and
therefore differs from `openapi.yaml` on exactly these points. Evidence: the file validates with `openapi-spec-validator` 0.9.0 (OpenAPI 3.0.3), all `$ref`s resolve,
and a one-off check against real POST, replay, GET, reversal and error responses on `novapay_test` found every returned field declared and every required field present
(the check script was not committed because PyYAML is not a project dependency). The schemas do not describe other endpoints, which still use `schema: {}`. If the
code adds a response field, this file must be edited by hand.

