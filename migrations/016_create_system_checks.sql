-- 016: last-known result of operational verifications (health endpoint:
-- "last trial balance verification timestamp", spec A9).
-- One row per check name, upserted by the application; not financial data.
--
-- Rollback: DROP TABLE system_checks;

BEGIN;

CREATE TABLE IF NOT EXISTS system_checks (
    check_name  VARCHAR(50) PRIMARY KEY,
    status      VARCHAR(20) NOT NULL,
    detail      TEXT,
    checked_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

COMMIT;
