BEGIN;

-- Assign a unique position to every ledger entry.
ALTER TABLE ledger_entries
ADD COLUMN chain_position BIGINT GENERATED ALWAYS AS IDENTITY;

ALTER TABLE ledger_entries
ADD CONSTRAINT ledger_entries_chain_position_unique
UNIQUE (chain_position);

-- Stores the current head of the hash chain.
CREATE TABLE ledger_chain_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    last_hash CHAR(64),
    last_position BIGINT NOT NULL DEFAULT 0
);

INSERT INTO ledger_chain_state (id, last_hash, last_position)
VALUES (1, NULL, 0);

COMMIT;