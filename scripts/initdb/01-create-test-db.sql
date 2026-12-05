-- Runs only when the Postgres data directory is first initialised.
-- Keeps the test database separate from the main `novapay` database.
CREATE DATABASE novapay_test OWNER novapay;
