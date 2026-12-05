# Coverage report

Measured in Docker (host pip has an SSL problem, so host coverage is not available).

* Command: `docker compose --profile test run --name npcov --no-deps --build tests sh -c "python scripts/migrate.py up --seed && python -m pytest tests -q -rs --cov=app --cov-report=term --cov-report=html:/tmp/cov_html --cov-report=json:/tmp/coverage.json"`, then `docker cp` of the two outputs.
* Result of this run: **387 passed, 6 skipped, 0 failed**, 574.70 s. **Line coverage 96%** (3,208 statements, 121 missed; `coverage.json` `totals`).
* The 6 skips are container-environment only (no docker CLI, no git checkout, `.env.example` and compose file outside the build context); they run on the host (see `docs/release/final-release-report.md`).
* Files: `coverage.json` (machine-readable), `html/index.html` (browsable report).
* Scope: coverage of `app/` only; scripts under `scripts/` are exercised by tests but not measured. Branch coverage was not enabled.
* The tests ran against `novapay_test` and added rows to it (normal for this suite); `novapay` was not touched.
* `html/`: coverage.py writes a `.gitignore` (`*`) into the report folder; it was removed so the HTML is committed.
