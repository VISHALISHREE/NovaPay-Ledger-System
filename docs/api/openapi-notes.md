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
