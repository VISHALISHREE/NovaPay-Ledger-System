# Credential rotation (database password)

The database password lives in exactly one place for local/compose use: `POSTGRES_PASSWORD` in `.env`
(git-ignored; `.env.example` holds only a placeholder). `docker-compose.yml` has **no default** - it refuses to start
without it (`${POSTGRES_PASSWORD:?...}`), and the app, migration and test services build `DATABASE_URL` from it.
For anything beyond a laptop use your platform's secret manager instead of a file.

## Rotate (data is preserved; nothing is dropped, reset or recreated)
```
python scripts/rotate_db_password.py --dry-run        # proves the current credential works on novapay and novapay_test
python scripts/rotate_db_password.py                  # rotate
docker compose up -d --force-recreate api             # app picks up the new value (db volume is kept)
rm .env.prev                                          # after you have confirmed everything works
```
How it stays safe:
* the new password is random (`secrets.token_urlsafe`) and is **never printed**, logged or put on a command line;
* the SCRAM-SHA-256 verifier is computed in Python and sent via `ALTER ROLE ... PASSWORD '<verifier>'` on stdin, so
  PostgreSQL (and its logs, even with `log_statement=all`) never sees the plaintext. Verified against a real
  PostgreSQL by `tests/integration/test_credentials_release.py`;
* it verifies the new password on both databases and that the old one is rejected; on any failure it restores the old
  verifier and leaves `.env` untouched; `.env` is replaced atomically, the previous copy is kept as `.env.prev`.

Existing pooled connections keep working until they are recycled, so also restart long-running clients.
Host-side commands should read the password from `.env` instead of typing it:
`set -a; . ./.env; set +a; export DATABASE_URL="postgresql+psycopg://novapay:${POSTGRES_PASSWORD}@127.0.0.1:5434/novapay_test"`.

## If something goes wrong
* Script aborted: nothing changed (it prints which step failed).
* `.env` lost/overwritten after a successful ALTER: connect inside the container (`docker compose exec db psql -U novapay`
  uses local trust auth) and set a new password with `\password novapay`, then update `.env`.
* Never reset by deleting the volume (`down -v`) - that deletes the ledger.

## Scope and limits
Rotates the compose database role. It does not rotate the JWT secret (`NOVAPAY_JWT_SECRET`; rotate in your secret manager
and restart), cloud credentials, or the credentials of any other system. The application connects as the database
owner role (a superuser in this compose setup); a least-privilege application role is recommended for production and
is not implemented here. Git history was cleaned of the retired default password on 2026-12-05 - see
`docs/release/git-history-cleanup.md`.
