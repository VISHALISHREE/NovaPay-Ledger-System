# ADR-001: Technology stack selection

**Status:** Accepted (written retrospectively in the final remediation. Git shows the stack, including `postgres:16`, the pinned
packages and the Dockerfile, in the initial commit, unchanged since; the original selection rationale was not recorded, so the "Why" column
and the alternatives below are a post-hoc justification, not minutes of a past decision). **Evidence:** `requirements.txt`, `Dockerfile`, `docker-compose.yml`.

## Context
PDF Part A8/E1 asks for a justified stack: PostgreSQL 15+, a typed server language (Node 20+ / Python 3.11+ / Java 21+),
Docker for everything, a test runner with coverage, and exact version pinning. The system is a financial ledger: exact decimal
arithmetic, ACID multi-row writes, row locking and database-enforced invariants matter more than raw request rate.

## Decision
| Concern | Choice | Pinned in | Why |
|---|---|---|---|
| Language | Python 3.12 (`python:3.12-slim`) | `Dockerfile` | Native `decimal.Decimal` (no floating-point for money), strong test tooling, meets the 3.11+ requirement |
| API | FastAPI 0.115.12, Uvicorn 0.34.0, Pydantic 2.11.3 | `requirements.txt` | Request validation from types, generated OpenAPI, dependency injection for testability |
| Database | PostgreSQL 16 (`postgres:16`) | `docker-compose.yml` | Row locks, partial/covering indexes, triggers for immutability, `NUMERIC(19,4)`, `CREATE INDEX CONCURRENTLY`; exceeds the 15+ requirement |
| Data access | SQLAlchemy 2.0.40 + psycopg 3.2.6 (raw SQL via `text()` for ledger queries) | `requirements.txt` | Explicit transactions and `FOR UPDATE`; raw SQL where precise lock/query control matters |
| Migrations | Plain versioned `.sql` files applied by `scripts/migrate.py` (checksums, no-transaction marker) | `migrations/`, ADR-004 | Reviewable DDL, online-DDL control, no ORM autogenerate surprises |
| Tests | pytest 8.3.5, pytest-cov 6.1.1, httpx 0.28.1 against a real PostgreSQL | `requirements.txt`, compose `tests` profile | Integration tests with real locking; coverage in Docker |
| Runtime | Docker Compose (db, migrate, api, tests profile) | `docker-compose.yml` | "All code must run in containers" (PDF E1) |

## Alternatives (post-hoc comparison; none was evaluated or prototyped in this project)
* Node.js + Prisma/Knex: equal PostgreSQL support, but JavaScript has no native decimal type; a library would be needed for money.
* Java 21 + Spring: strong typing and JDBC locking, higher ceremony for the same result at this project size.
* Storing money as integer minor units: valid per PDF, but multi-currency scales (JPY 0, KWD 3) complicate it; `NUMERIC(19,4)` + `Decimal` was chosen.

## Consequences and honest notes
* Python's GIL is irrelevant to throughput here: the bottleneck is the single chain-row lock (ADR-002).
* **Alembic is listed in `requirements.txt` but is not used** by any code; the custom runner replaced it. It is a leftover
  dependency and could be removed.
* The base image is pinned to `python:3.12-slim` (minor version), not to an exact patch or digest as PDF E1 suggests.
* *(Phase 1 update, 2026-12-12: `.github/workflows/ci.yml`, `.pre-commit-config.yaml` and `.github/CONTRIBUTING.md` were added; the workflow has never been executed and `ruff` could not be run in the working environment.)* Originally: no linter, formatter or pre-commit hook is configured and there is no CI pipeline (PDF E2 recommends them). Open item until the workflow has run.
* The repository layout differs from the PDF's mandatory tree (`src/` exists, but `controllers/`, `middleware/`, `validators/` and `config/` are not separate packages; route handlers stay in `src/routes/`); see `docs/submission-notes.md`.
