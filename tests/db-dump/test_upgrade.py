"""Integration tests for the guard. All commands are scoped to rehearse.database()."""

import sys
import unittest

from rehearse import KUBE, contents, database, restore, seed, snapshot, sql

COMPONENT = KUBE / "components/pg-upgrade-guard"
sys.path.insert(0, str(COMPONENT))
import guard

OLD = "a" * 64
NEW = "b" * 64
NEXT = "c" * 64


class Fixture:
    """Trusted application hooks for seven synthetic tables and one writer."""

    def __init__(self, run):
        self.run = run
        self.before = contents(run, "authentik")
        self.backups = {}
        self.migrations = 0
        self.probes = []

    def backup(self, a):
        self.run(
            "psql -X -U writer -d authentik -c 'SELECT 1'",
            expect_error=b"too many connections for database",
        )
        identity, archive = snapshot(self.run, a.token)
        self.backups[a.token, identity] = archive
        return identity

    def restore(self, a, identity):
        restore(self.run, self.backups[a.token, identity], a.candidate, create=False)
        return True

    def verify_copy(self, a):
        if contents(self.run, a.candidate) != self.before:
            return False
        sql(
            self.run,
            "GRANT SELECT, UPDATE ON authentik_core_user TO writer",
            a.candidate,
            "authentik",
        )
        return True

    def migrate(self, a):
        self.migrations += 1
        sql(
            self.run,
            "ALTER TABLE django_migrations ADD COLUMN v2 bool DEFAULT true;"
            "INSERT INTO django_migrations VALUES (129,'new schema',true)",
            a.candidate,
            "authentik",
        )
        return True

    def healthy(self, a):
        self.run("pg_amcheck --install-missing --parent-check --heapallindexed " + a.candidate)
        return (
            sql(
                self.run,
                """BEGIN;
            SELECT count(*) FROM django_migrations WHERE v2;
            SET LOCAL ROLE writer;
            UPDATE authentik_core_user SET value='probe' WHERE id=1 RETURNING value;
            ROLLBACK;""",
                a.candidate,
            )
            == b"129\nprobe"
        )

    def source_unchanged(self, a):
        return contents(self.run, a.db, role="postgres") == self.before

    def verify_release(self, a, release):
        self.probes.append(release)
        self.run(
            f"psql -X -U writer -d {a.db} -c 'SELECT 1'",
            expect_error=b"too many connections for database",
        )
        # Use the stable name, expected schema generation and real writer privileges.
        expected = b"129|t" if release == a.target else b"128|f"
        return (
            sql(
                self.run,
                """BEGIN;
            SELECT count(*), bool_and(to_jsonb(m) ? 'v2') FROM django_migrations m;
            SET LOCAL ROLE writer;
            UPDATE authentik_core_user SET value='smoke' WHERE id=1 RETURNING value;
            ROLLBACK;""",
                a.db,
            )
            == expected + b"\nsmoke"
        )


class GuardTests(unittest.TestCase):
    def setUp(self):
        fixture = database()
        self.run_db = fixture.__enter__()
        self.addCleanup(fixture.__exit__, None, None, None)
        seed(self.run_db)
        self.app = Fixture(self.run_db)
        self.control((COMPONENT / "journal.sql").read_text())
        self.control(f"""ALTER ROLE writer LOGIN;
            INSERT INTO upgrade_guard.targets SELECT datname,oid,datdba,'writer'::regrole,'{OLD}' FROM pg_database
            WHERE datname='authentik';""")

    def control(self, query):
        return sql(self.run_db, query, "postgres")

    def attempt(self, target=NEW, **overrides):
        options = {
            "db": "authentik",
            "owner": "authentik",
            "writer": "writer",
            "previous": OLD,
            "target": target,
        }
        return guard.upgrade(self.control, self.app, **(options | overrides))

    def test_promote(self):
        a, result = self.attempt()
        self.assertEqual(result, "promoted")
        self.assertEqual(self.app.probes, [NEW])
        self.assertEqual(self.control("SELECT release FROM upgrade_guard.targets"), NEW.encode())
        self.assertEqual(
            sql(self.run_db, "SELECT count(*) FROM django_migrations WHERE v2"), b"129"
        )
        self.assertEqual(
            sql(self.run_db, "SELECT value FROM authentik_core_user WHERE id=1", role="writer"),
            b"fixture-1",
        )
        self.assertEqual(
            self.control(f"SELECT datallowconn FROM pg_database WHERE datname='{a.retained}'"), b"f"
        )
        with self.assertRaisesRegex(RuntimeError, "guard condition failed"):
            self.attempt(NEXT)  # previous digest is stale

    def test_failed_migration_and_replay(self):
        def fail(a):
            Fixture.migrate(self.app, a)
            sql(
                self.run_db,
                "BEGIN; DELETE FROM authentik_core_user; SELECT 1/0; COMMIT",
                a.candidate,
                "authentik",
                expect_error=b"division by zero",
            )
            return False

        self.app.migrate = fail
        a, result = self.attempt()
        self.assertEqual(result, "quarantined")
        self.assertEqual(self.app.probes, [OLD])
        self.run_db("pg_ctl -w -m fast -l /work/server.log restart")
        self.assertEqual(contents(self.run_db, "authentik"), self.app.before)
        self.assertEqual(
            sql(self.run_db, "SELECT count(*) FROM authentik_core_user", role="writer"), b"128"
        )
        self.assertEqual(
            self.control(f"SELECT datallowconn FROM pg_database WHERE datname='{a.candidate}'"),
            b"f",
        )
        saved = self.control("SELECT backup_id FROM upgrade_guard.attempts")
        self.assertIn((a.token, saved.decode()), self.app.backups)
        with self.assertRaisesRegex(RuntimeError, "release already attempted"):
            self.attempt()
        self.assertEqual(self.app.migrations, 1)
        self.assertEqual(self.control("SELECT backup_id FROM upgrade_guard.attempts"), saved)

    def test_rejected_stable_name_restores_previous_database(self):
        def reject(a, release):
            return Fixture.verify_release(self.app, a, release) and release == OLD

        self.app.verify_release = reject
        a, result = self.attempt()
        self.assertEqual(result, "quarantined")
        self.assertEqual(self.app.probes, [NEW, OLD])
        self.run_db("pg_ctl -w -m fast -l /work/server.log restart")
        self.assertEqual(contents(self.run_db, a.db), self.app.before)
        self.assertEqual(
            self.control("""SELECT j.failed_phase,t.release,d.datname,d.datconnlimit,c.datname,c.datallowconn
                FROM upgrade_guard.attempts j JOIN upgrade_guard.targets t USING(db)
                JOIN pg_database d ON d.oid=t.active_oid AND d.oid=j.source_oid
                JOIN pg_database c ON c.oid=j.candidate_oid"""),
            f"staged|{OLD}|authentik|-1|{a.candidate}|f".encode(),
        )
        with self.assertRaisesRegex(RuntimeError, "release already attempted"):
            self.attempt()
        self.assertEqual(len(self.app.backups), 1)

    def test_uncertain_stable_probe_holds_both_databases(self):
        self.app.verify_release = lambda a, release: None
        with self.assertRaises(guard.Hold):
            self.attempt()
        self.run_db("pg_ctl -w -m fast -l /work/server.log restart")
        self.assertEqual(
            self.control("""SELECT j.phase,j.failed_phase,s.datallowconn,c.datname,c.datconnlimit
                FROM upgrade_guard.attempts j JOIN pg_database s ON s.oid=j.source_oid
                JOIN pg_database c ON c.oid=j.candidate_oid"""),
            b"hold|staged|f|authentik|0",
        )
        with self.assertRaisesRegex(RuntimeError, "unresolved upgrade"):
            self.attempt(NEXT)

    def test_unverified_prior_release_stays_closed(self):
        self.app.verify_release = lambda a, release: False
        with self.assertRaises(guard.Hold):
            self.attempt()
        self.assertEqual(
            self.control("""SELECT j.phase,j.failed_phase,s.datname,s.datconnlimit,c.datallowconn
                FROM upgrade_guard.attempts j JOIN pg_database s ON s.oid=j.source_oid
                JOIN pg_database c ON c.oid=j.candidate_oid"""),
            b"hold|fallback|authentik|0|f",
        )
        self.assertEqual(contents(self.run_db, "authentik", role="postgres"), self.app.before)

    def test_prior_release_probe_cannot_change_the_original(self):
        def late_write(a, release):
            sql(self.run_db, "UPDATE authentik_core_user SET value='late' WHERE id=1", a.db)
            return True

        self.app.backup = lambda a: ""
        self.app.verify_release = late_write
        with self.assertRaises(guard.Hold):
            self.attempt()
        self.assertEqual(
            self.control("""SELECT j.phase,j.failed_phase,s.datconnlimit
                FROM upgrade_guard.attempts j JOIN pg_database s ON s.oid=j.source_oid"""),
            b"hold|fallback|0",
        )

    def test_enrollment_failure_does_not_open_the_staged_database(self):
        self.control("""CREATE FUNCTION stop_promotion() RETURNS trigger LANGUAGE plpgsql AS
            $$ BEGIN RAISE EXCEPTION 'injected enrollment failure'; END $$;
            CREATE TRIGGER stop_promotion BEFORE UPDATE ON upgrade_guard.targets
            FOR EACH ROW EXECUTE FUNCTION stop_promotion();""")
        with self.assertRaisesRegex(RuntimeError, "injected enrollment failure"):
            self.attempt()
        self.assertEqual(self.app.probes, [NEW])
        self.assertEqual(
            self.control("""SELECT j.phase,t.release,s.datallowconn,c.datname,c.datconnlimit
                FROM upgrade_guard.attempts j JOIN upgrade_guard.targets t USING(db)
                JOIN pg_database s ON s.oid=t.active_oid AND s.oid=j.source_oid
                JOIN pg_database c ON c.oid=j.candidate_oid"""),
            f"staged|{OLD}|f|authentik|0".encode(),
        )
        with self.assertRaisesRegex(RuntimeError, "unresolved upgrade"):
            self.attempt(NEXT)

    def test_cutover_transaction_failure(self):
        # Fail AFTER both renames, while changing the journal's active database OID.
        self.control("""CREATE FUNCTION stop_switch() RETURNS trigger LANGUAGE plpgsql AS
            $$ BEGIN RAISE EXCEPTION 'injected switch failure'; END $$;
            CREATE TRIGGER stop_switch BEFORE UPDATE ON upgrade_guard.attempts
            FOR EACH ROW WHEN (NEW.phase='staged') EXECUTE FUNCTION stop_switch();""")
        with self.assertRaisesRegex(RuntimeError, "injected switch failure"):
            self.attempt()
        self.assertEqual(
            self.control("""SELECT phase, t.release, d.datname, d.datconnlimit
            FROM upgrade_guard.attempts j JOIN upgrade_guard.targets t USING (db)
            JOIN pg_database d ON d.oid=t.active_oid AND d.oid=j.source_oid"""),
            f"checking|{OLD}|authentik|0".encode(),
        )
        self.assertEqual(contents(self.run_db, "authentik", role="postgres"), self.app.before)
        with self.assertRaisesRegex(RuntimeError, "unresolved upgrade"):
            self.attempt(NEXT)

    def test_unhealthy_release(self):
        self.app.healthy = lambda a: False
        self.assertEqual(self.attempt()[1], "quarantined")
        self.assertEqual(
            self.control("SELECT failed_phase FROM upgrade_guard.attempts"), b"checking"
        )
        self.assertEqual(contents(self.run_db, "authentik"), self.app.before)

    def test_no_snapshot(self):
        self.app.backup = lambda a: ""
        self.assertEqual(self.attempt()[1], "quarantined")
        self.assertEqual(self.app.migrations, 0)
        self.assertEqual(
            self.control("SELECT datconnlimit FROM pg_database WHERE datname='authentik'"), b"-1"
        )

    def test_ambiguous_backup_and_other_release(self):
        def timeout(a):
            raise TimeoutError()

        self.app.backup = timeout
        with self.assertRaises(guard.Hold):
            self.attempt()
        self.assertEqual(self.control("SELECT phase FROM upgrade_guard.attempts"), b"hold")
        with self.assertRaisesRegex(RuntimeError, "unresolved upgrade"):
            self.attempt(NEXT)
        self.assertEqual(
            self.control("SELECT datconnlimit FROM pg_database WHERE datname='authentik'"), b"0"
        )

    def test_failed_copy_check(self):
        # An archive that restores but does not contain the expected data.
        def mismatch(a):
            sql(self.run_db, "DELETE FROM authentik_core_user WHERE id=1", a.candidate, a.owner)
            return Fixture.verify_copy(self.app, a)

        self.app.verify_copy = mismatch
        a, result = self.attempt()
        self.assertEqual(result, "quarantined")
        self.assertEqual(self.app.migrations, 0)
        self.assertEqual(
            self.control("SELECT failed_phase FROM upgrade_guard.attempts"), b"restoring"
        )
        self.assertEqual(contents(self.run_db, a.db), self.app.before)

    def test_late_write_blocks_fallback(self):
        def failed_check(a):
            # Simulate an unexpected privileged writer bypassing the ordinary connection cap.
            sql(self.run_db, "UPDATE authentik_core_user SET value='new' WHERE id=1")
            return False

        self.app.healthy = failed_check
        with self.assertRaises(guard.Hold):
            self.attempt()
        self.assertEqual(self.control("SELECT phase FROM upgrade_guard.attempts"), b"hold")
        self.assertEqual(
            sql(self.run_db, "SELECT value FROM authentik_core_user WHERE id=1"), b"new"
        )
        self.assertEqual(
            self.control("SELECT datconnlimit FROM pg_database WHERE datname='authentik'"), b"0"
        )

    def test_interrupted_attempt_survives_restart(self):
        def interrupt(a):
            with self.assertRaisesRegex(RuntimeError, "unresolved upgrade"):
                self.attempt(NEXT)
            raise KeyboardInterrupt()

        self.app.backup = interrupt
        with self.assertRaises(KeyboardInterrupt):
            self.attempt()
        self.run_db("pg_ctl -w -m fast -l /work/server.log restart")
        with self.assertRaisesRegex(RuntimeError, "unresolved upgrade"):
            self.attempt(NEXT)
        self.assertEqual(self.control("SELECT phase FROM upgrade_guard.attempts"), b"frozen")

    def test_snapshot_cannot_be_reused_for_next_release(self):
        self.app.backup = lambda a: "e" * 64
        self.app.restore = lambda a, snapshot: False
        self.assertEqual(self.attempt()[1], "quarantined")
        with self.assertRaises(guard.Hold) as held:
            self.attempt(NEXT)
        self.assertIn("duplicate key", str(held.exception.__cause__))
        self.assertEqual(self.app.migrations, 0)
        self.assertEqual(self.control("SELECT count(backup_id) FROM upgrade_guard.attempts"), b"1")

    def test_unexpected_check_result(self):
        self.app.backup = lambda a: "d" * 64
        self.app.restore = lambda a, snapshot: None
        with self.assertRaises(guard.Hold):
            self.attempt()
        self.assertEqual(self.app.migrations, 0)
        self.assertEqual(self.control("SELECT phase FROM upgrade_guard.attempts"), b"hold")

    def test_reject_bad_metadata(self):
        for invalid in (
            {"owner": "postgres"},
            {"db": "postgres"},
            {"writer": "authentik"},
            {"target": OLD},
            {"target": "mutable-tag"},
            {"db": "bad'identifier"},
            {"pause": "bad'identifier"},
        ):
            with self.assertRaises((ValueError, RuntimeError)):
                self.attempt(**invalid)
        self.assertEqual(self.control("SELECT count(*) FROM upgrade_guard.attempts"), b"0")


if __name__ == "__main__":
    unittest.main()
