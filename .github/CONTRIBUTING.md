# Contributing

* Commit messages follow Conventional Commits: `type(scope): subject` with type one of feat, fix, docs, refactor, test, chore, perf, build, ci.
  CI (`.github/workflows/ci.yml`) and the pre-commit hook enforce it.
* Never edit an applied migration; add a new numbered file with a documented rollback in its header (`scripts/migrate.py rollback-info`).
* Run the targeted tests while developing and the full suite before a commit (`docker compose --profile test run --rm tests`).
* Never commit `.env`, credentials or generated PDFs' secrets; never disable the immutability triggers.
