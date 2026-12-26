-- Install after journal.sql. One record per explicitly enrolled single-writer service.
BEGIN;
CREATE TABLE upgrade_guard.traffic (
    db name PRIMARY KEY REFERENCES upgrade_guard.targets(db),
    request uuid,
    acknowledged uuid,
    requested_at timestamptz,
    max_copies integer NOT NULL CHECK (max_copies BETWEEN 1 AND 100),
    CHECK ((request IS NULL) = (requested_at IS NULL)),
    CHECK (acknowledged IS NULL OR (request IS NOT NULL AND request = acknowledged))
);
REVOKE ALL ON upgrade_guard.traffic FROM PUBLIC;
COMMIT;
