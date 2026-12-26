-- Install once in a separate maintenance database. Only the coordinator owns this schema.
BEGIN;
CREATE SCHEMA upgrade_guard;
REVOKE ALL ON SCHEMA upgrade_guard FROM PUBLIC;

CREATE TABLE upgrade_guard.targets (
    db name PRIMARY KEY,
    active_oid oid NOT NULL UNIQUE,
    owner_oid oid NOT NULL,
    writer_oid oid NOT NULL CHECK (writer_oid <> owner_oid),
    release text NOT NULL CHECK (release ~ '^[0-9a-f]{64}$')
);

CREATE TABLE upgrade_guard.attempts (
    id uuid PRIMARY KEY,
    db name NOT NULL REFERENCES upgrade_guard.targets(db),
    source_oid oid NOT NULL,
    candidate_oid oid,
    previous text NOT NULL,
    target text NOT NULL CHECK (target ~ '^[0-9a-f]{64}$' AND target <> previous),
    phase text NOT NULL CHECK (phase IN
        ('frozen', 'backed_up', 'restoring', 'migrating', 'checking',
         'staged', 'fallback', 'promoted', 'quarantined', 'hold')),
    backup_id text CHECK (backup_id ~ '^[0-9a-f]{64}$'),
    failed_phase text,
    started_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (db, backup_id),
    UNIQUE (db, target)
);

-- A process crash or uncertain result blocks even a different release.
CREATE UNIQUE INDEX one_guard_per_database ON upgrade_guard.attempts(db)
WHERE phase NOT IN ('promoted','quarantined');
COMMIT;
