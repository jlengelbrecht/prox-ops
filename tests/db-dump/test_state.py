"""End-to-end state recovery tests against disposable PostgreSQL, files, MinIO and Restic."""

import io
import json
import sys
import unittest
from contextlib import contextmanager, redirect_stdout
from unittest.mock import patch
from uuid import uuid4

from rehearse import KUBE, database, require, restore, sql
from state_stores import ASSETS, Binding, hashes, repository, storage

COMPONENT = KUBE / "components/pg-upgrade-guard"
sys.path.insert(0, str(COMPONENT))
from reconcile import reconcile

DB = "authentik"
OLD, NEW, BAD = ("a" * 64, "b" * 64, "c" * 64)
SEED = {
    "files/config.ini": b"[fixture]\nrevision=1\n",
    "files/empty": b"",
    "objects/export.bin": bytes(range(256)),
    "objects/nested/index.txt": b"records=256\n",
}


def changed(parts):
    return parts | {
        "files/config.ini": parts["files/config.ini"] + b"updated=true\n",
        "objects/export.bin": parts["objects/export.bin"] + b"\x00\xff",
    }


def catalog(run, db, role="postgres"):
    return json.loads(
        sql(
            run,
            """SELECT row_to_json(s) FROM (
        SELECT state.*, (SELECT jsonb_agg(title ORDER BY id) FROM documents) AS titles
        FROM state) s""",
            db,
            role,
        )
    )


def inventory(row, parts, release):
    require(row["release"] == release, "wrong release")
    expected = ["first", "second"]
    if release != OLD:
        expected.append("revision")
    if release == BAD:
        expected.append("rejected")
    require(row["titles"] == expected, "unexpected database records")
    require(set(parts) == set(ASSETS) and hashes(parts) == row["inventory"], "mixed state")


def read_state(run, assets, db, release, role="postgres"):
    row = catalog(run, db, role)
    parts = assets.read(row["generation"])
    inventory(row, parts, release)
    return row, parts


def write_state(run, assets, db, generation, release, parts):
    assets.write(generation, parts)
    require(release in (OLD, NEW, BAD), "unexpected fixture release")
    # The application finds both storage locations via one database row.
    sql(
        run,
        f"""UPDATE state SET generation='{generation}', release='{release}',
            inventory='{json.dumps(hashes(parts))}'::jsonb;""",
        db,
        DB,
    )


def restore_set(run, assets, db, generation, binding, parts):
    archive = parts["database.dump"]
    payload = {name: parts[name] for name in ASSETS}
    restore(run, archive, db, create=False)
    row = catalog(run, db)
    inventory(row, payload, binding.previous)
    require(row["generation"] != generation, "would overwrite the original")
    assets.write(generation, payload)
    sql(
        run,
        f"""UPDATE state SET generation='{generation}';
        GRANT SELECT ON state, documents TO writer;""",
        db,
        DB,
    )
    require(read_state(run, assets, db, binding.previous)[1] == payload, "restore mismatch")


class Coordinated:
    """The fixture has just one writer and immutable storage for each published generation."""

    def __init__(self, run, assets, repo):
        self.run, self.assets, self.repo = run, assets, repo
        self.migrations = 0
        self.probes = []

    def control(self, query):
        return sql(self.run, query, "postgres").decode()

    def backup(self, a):
        require(
            self.control("""SELECT g.acknowledged=g.request AND d.datconnlimit=0
                FROM upgrade_guard.traffic g JOIN pg_database d ON d.datname=g.db""")
            == "t",
            "capture outside pause",
        )
        self.binding = Binding(a.db, a.token, a.previous, a.target)
        self.before = read_state(self.run, self.assets, a.db, a.previous)
        archive = self.run("pg_dump -Fc authentik")
        snapshot = self.repo.save(self.binding, self.before[1] | {"database.dump": archive})
        require(self.source_unchanged(a), "source changed during capture")
        return snapshot

    def source_unchanged(self, a):
        return read_state(self.run, self.assets, a.db, a.previous) == self.before

    def restore(self, a, snapshot):
        parts = self.repo.load(self.binding, snapshot)
        restore_set(self.run, self.assets, a.candidate, a.token, self.binding, parts)
        return True

    def verify_copy(self, a):
        row, parts = read_state(self.run, self.assets, a.candidate, a.previous)
        return row["generation"] == a.token and parts == self.before[1]

    def migrate(self, a):
        self.migrations += 1
        _, restored = read_state(self.run, self.assets, a.candidate, a.previous)
        sql(
            self.run,
            "INSERT INTO documents VALUES (3,'revision')"
            if a.target == NEW
            else "INSERT INTO documents VALUES (4,'rejected')",
            a.candidate,
            DB,
        )
        write_state(self.run, self.assets, a.candidate, a.token, a.target, changed(restored))
        return True

    def healthy(self, a):
        row, parts = read_state(self.run, self.assets, a.candidate, a.target)
        return row["generation"] == a.token and parts == changed(self.before[1])

    def verify_release(self, a, release):
        self.probes.append(release)
        row, parts = read_state(self.run, self.assets, a.db, release)
        require(self.assets.read(self.before[0]["generation"]) == self.before[1], "source drift")
        if release == a.previous:
            return (row, parts) == self.before
        require(row["generation"] == a.token and parts == changed(self.before[1]), "wrong copy")
        # A known application rejection after the candidate has the stable database name.
        return release != BAD

    def request(self, previous, target):
        def acknowledge(query):
            result = self.control(query)
            if result == "drain":
                # The fixture's only ordinary writer runs synchronously in this test.
                self.control("UPDATE upgrade_guard.traffic SET acknowledged=request")
            return result

        output = io.StringIO()
        with redirect_stdout(output):
            ok = reconcile(
                acknowledge,
                self,
                db=DB,
                owner=DB,
                writer="writer",
                previous=previous,
                target=target,
                drain_timeout=0,
            )
        result = json.loads(output.getvalue())["result"]
        require(ok == (result in {"promoted", "current"}), "inconsistent decision")
        return result

    def point(self, target):
        row = json.loads(
            self.control(f"""SELECT row_to_json(j) FROM upgrade_guard.attempts j
            WHERE j.target='{target}'""")
        )
        binding = Binding(row["db"], row["id"].replace("-", ""), row["previous"], row["target"])
        return binding, row["backup_id"]


@contextmanager
def fixture(repo):
    with database() as run, storage() as assets:
        app = Coordinated(run, assets, repo)
        for schema in ("journal.sql", "traffic.sql"):
            app.control((COMPONENT / schema).read_text())
        app.control(f"""INSERT INTO upgrade_guard.targets
            SELECT datname,oid,datdba,'writer'::regrole,'{OLD}'
            FROM pg_database WHERE datname='authentik';
            INSERT INTO upgrade_guard.traffic(db,max_copies) VALUES ('authentik',4);""")
        sql(
            run,
            """CREATE TABLE state (generation text, release text, inventory jsonb);
            INSERT INTO state DEFAULT VALUES;
            CREATE TABLE documents (id int PRIMARY KEY, title text NOT NULL);
            INSERT INTO documents VALUES (1,'first'),(2,'second');
            GRANT SELECT ON state, documents TO writer;""",
            DB,
            DB,
        )
        write_state(run, assets, DB, uuid4().hex, OLD, SEED)
        yield app


class StateTests(unittest.TestCase):
    def assert_held(self, app, phase):
        self.assertEqual(app.request(OLD, NEW), "hold")
        self.assertEqual(app.migrations, 0)
        self.assertEqual(
            app.control("""SELECT j.phase,j.failed_phase,g.acknowledged=g.request,d.datconnlimit
                FROM upgrade_guard.attempts j JOIN upgrade_guard.traffic g USING(db)
                JOIN pg_database d ON d.oid=j.source_oid"""),
            f"hold|{phase}|t|0",
        )
        app.run("pg_ctl -w -m fast -l /work/server.log restart")
        app.run(
            "psql -X -U writer -d authentik -c 'SELECT 1'",
            expect_error=b"too many connections for database",
        )
        self.assertEqual(app.request(OLD, NEW), "blocked")
        self.assertEqual(app.request(OLD, BAD), "blocked")
        self.assertEqual(app.control("SELECT count(*) FROM upgrade_guard.attempts"), "1")

    def test_missing_file_in_archive(self):
        with repository() as repo, fixture(repo) as app:
            snapshot = repo.snapshot

            def omit_file(folder, binding):
                # A valid Restic snapshot can still omit required application state.
                repo.run(f"rm -- {folder}/files/empty")
                return snapshot(folder, binding)

            with patch.object(repo, "snapshot", omit_file):
                self.assert_held(app, "restoring")
            with self.assertRaisesRegex(RuntimeError, "unexpected backup inventory"):
                repo.load(*app.point(NEW))
            self.assertEqual(read_state(app.run, app.assets, DB, OLD), app.before)

    def test_stale_object_with_matching_archive_checksums(self):
        with repository() as repo, fixture(repo) as app:
            save = repo.save

            def mix_generations(binding, parts):
                # Recalculate every archive digest around a same-sized stale object.
                return save(
                    binding, parts | {"objects/export.bin": SEED["objects/export.bin"][::-1]}
                )

            with patch.object(repo, "save", mix_generations):
                self.assert_held(app, "restoring")
            parts = repo.load(*app.point(NEW))
            with self.assertRaisesRegex(RuntimeError, "mixed state"):
                inventory(catalog(app.run, DB), {k: parts[k] for k in ASSETS}, OLD)
            self.assertEqual(read_state(app.run, app.assets, DB, OLD), app.before)

    def test_interrupted_restore_after_file_write(self):
        with repository() as repo, fixture(repo) as app:

            def stop_before_objects(generation, parts):
                local, _ = app.assets.paths(generation)[0]
                app.assets.call("rcat", f"{local}/files/config.ini", data=parts["files/config.ini"])
                raise TimeoutError("interrupted between storage writes")

            with patch.object(app.assets, "write", stop_before_objects):
                self.assert_held(app, "restoring")
            self.assertEqual(read_state(app.run, app.assets, DB, OLD), app.before)
            binding, snapshot = app.point(NEW)
            parts = repo.load(binding, snapshot)
            local, _ = app.assets.paths(binding.attempt)[0]
            self.assertEqual(
                app.assets.call("cat", f"{local}/files/config.ini"), parts["files/config.ini"]
            )

    def test_late_object_write_during_capture(self):
        with repository() as repo, fixture(repo) as app:
            save = repo.save

            def change_original(binding, parts):
                snapshot = save(binding, parts)
                generation = app.before[0]["generation"]
                app.assets.call(
                    "rcat",
                    f"lab:fixture/{generation}/objects/export.bin",
                    data=SEED["objects/export.bin"][::-1],
                )
                return snapshot

            with patch.object(repo, "save", change_original):
                self.assert_held(app, "frozen")
            with self.assertRaisesRegex(RuntimeError, "mixed state"):
                read_state(app.run, app.assets, DB, OLD)

    def test_promote_reject_and_cold_restore(self):
        with repository() as repo:
            with fixture(repo) as app:
                self.assertEqual(app.request(OLD, NEW), "promoted")
                first = app.point(NEW)
                live = read_state(app.run, app.assets, DB, NEW, "writer")
                self.assertEqual(live[1], changed(SEED))
                self.assertEqual(live[0]["generation"], first[0].attempt)
                self.assertEqual(app.request(NEW, BAD), "quarantined")
                self.assertEqual(app.probes, [NEW, BAD, NEW])
                second = app.point(BAD)
                self.assertNotEqual(first[1], second[1])
                app.run("pg_ctl -w -m fast -l /work/server.log restart")
                self.assertEqual(app.request(NEW, BAD), "quarantined")
                self.assertEqual(app.point(BAD), second)
                self.assertEqual(app.migrations, 2)
                self.assertEqual(read_state(app.run, app.assets, DB, NEW, "writer"), live)
                self.assertEqual(
                    app.control("SELECT request IS NULL FROM upgrade_guard.traffic"), "t"
                )

            # Only the Restic repository and the journal references survive.
            # Recover the older snapshot first, even though a newer one is available.
            del app
            self.assertEqual(repo.run("ls -A /dump"), b"")
            repo.run("restic --no-cache check --read-data")
            with self.assertRaisesRegex(RuntimeError, "mismatched recovery point"):
                repo.load(first[0], second[1])
            for (binding, snapshot), expected in [(first, SEED), (second, changed(SEED))]:
                with database() as run, storage() as assets:
                    sql(run, "REVOKE CONNECT ON DATABASE authentik FROM PUBLIC, writer", "postgres")
                    parts = repo.load(binding, snapshot)
                    restore_set(run, assets, DB, uuid4().hex, binding, parts)
                    run("pg_ctl -w -m fast -l /work/server.log restart")
                    run(
                        "psql -X -U writer -d authentik -c 'SELECT 1'",
                        expect_error=b"permission denied for database",
                    )
                    self.assertEqual(read_state(run, assets, DB, binding.previous)[1], expected)
                    sql(run, "GRANT CONNECT ON DATABASE authentik TO writer", "postgres")
                    self.assertEqual(
                        read_state(run, assets, DB, binding.previous, "writer")[1], expected
                    )


if __name__ == "__main__":
    unittest.main()
