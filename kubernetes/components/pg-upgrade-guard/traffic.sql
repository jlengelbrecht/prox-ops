-- Install after journal.sql. One record per explicitly enrolled single-writer service.
BEGIN;
CREATE TABLE upgrade_guard.traffic (
    db name PRIMARY KEY REFERENCES upgrade_guard.targets(db),
    -- The writer observes pause_id even after the drain handshake is cleared.
    pause_id uuid,
    request uuid,
    acknowledged uuid,
    requested_at timestamptz,
    last_resumed uuid,
    max_copies integer NOT NULL CHECK (max_copies BETWEEN 1 AND 100),
    CHECK ((pause_id IS NULL) = (requested_at IS NULL)),
    CHECK (request IS NULL OR (pause_id IS NOT NULL AND request = pause_id)),
    CHECK (acknowledged IS NULL OR (request IS NOT NULL AND request = acknowledged))
);
REVOKE ALL ON upgrade_guard.traffic FROM PUBLIC;
COMMIT;
