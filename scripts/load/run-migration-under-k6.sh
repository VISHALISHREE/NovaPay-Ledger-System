#!/usr/bin/env bash
# Day 14: run the k6 continuous-load test and apply pending migrations partway through. ISOLATED DATABASE ONLY.
#   DATABASE_URL=postgresql+psycopg://...@127.0.0.1:PORT/novapay_k6 BASE_URL_FOR_K6=http://host.docker.internal:8199 \
#   SEED_DIR=/abs/dir/with/seed.json  scripts/load/run-migration-under-k6.sh
set -euo pipefail
case "${DATABASE_URL:?}" in */novapay|*/novapay\?*) echo "REFUSED: live database" >&2; exit 2;; esac
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
docker run --rm -v "${SEED_DIR:?}:/seed" -v "$ROOT/backend/tests/load:/load" \
  -e BASE_URL="${BASE_URL_FOR_K6:?}" -e SEED=/seed/seed.json -e DURATION="${DURATION:-40s}" \
  grafana/k6 run --summary-export=/seed/k6-summary.json /load/migration-during-load.js &
K6=$!
sleep "${MIGRATE_AT:-15}"
( cd "$ROOT" && python scripts/migrate.py up )
wait $K6
