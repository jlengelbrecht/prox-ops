"""Fail-closed checks for the release and traffic handshake against disposable PostgreSQL."""

import io
import json
import sys
import unittest
from contextlib import redirect_stdout

from rehearse import KUBE, database, seed, sql
from test_upgrade import NEW, NEXT, OLD, Fixture

COMPONENT = KUBE / "components/pg-upgrade-guard"
sys.path.insert(0, str(COMPONENT))
from reconcile import reconcile


class QuietFixture(Fixture):
    def backup(self, attempt):
        # Keep the standalone rehearsal's progress message out of the event stream.
        with redirect_stdout(io.StringIO()):
            return super().backup(attempt)


class ReconcileTests(unittest.TestCase):
    def setUp(self):
        fixture = database()
        self.run_db = fixture.__enter__()
        self.addCleanup(fixture.__exit__, None, None, None)
        for schema in ("journal.sql", "traffic.sql"):
            self.control((COMPONENT / schema).read_text())
        self.control(f"""INSERT INTO upgrade_guard.targets
            SELECT datname,oid,datdba,'writer'::regrole,'{OLD}'
            FROM pg_database WHERE datname='authentik';
            INSERT INTO upgrade_guard.traffic(db,max_copies) VALUES ('authentik',1);""")

    def control(self, query):
        return sql(self.run_db, query, "postgres").decode()

    def acknowledge(self, query):
        result = self.control(query)
        if result == "drain":
            self.control("UPDATE upgrade_guard.traffic SET acknowledged=request")
        return result

    def rejected(self, expected, *, target=NEW, previous=OLD, control=None, app=None):
        output = io.StringIO()
        with redirect_stdout(output):
            success = reconcile(
                control or self.control,
                app,
                db="authentik",
                owner="authentik",
                writer="writer",
                previous=previous,
                target=target,
                drain_timeout=0,
            )
        self.assertFalse(success)
        event = json.loads(output.getvalue())
        self.assertEqual(set(event), {"component", "release", "result", "correlation"})
        self.assertEqual(event["component"], "pg_upgrade_guard")
        self.assertEqual(event["release"], target)
        self.assertEqual(event["result"], expected)
        self.assertRegex(event["correlation"], "^[a-f0-9]{32}$")
        return event["correlation"]

    def test_missing_ack_blocks_retry_even_after_restart(self):
        token = self.rejected("drain_timeout")
        self.run_db("pg_ctl -w -m fast -l /work/server.log restart")
        self.control("UPDATE upgrade_guard.traffic SET acknowledged=request")
        self.rejected("blocked", target=NEXT)
        self.assertEqual(
            self.control("SELECT replace(request::text,'-','') FROM upgrade_guard.traffic"),
            token,
        )
        self.assertEqual(self.control("SELECT count(*) FROM upgrade_guard.attempts"), "0")

    def test_stale_or_unregistered_does_not_drain(self):
        self.rejected("stale", previous=NEXT)
        self.assertEqual(self.control("SELECT request IS NULL FROM upgrade_guard.traffic"), "t")
        self.control("DELETE FROM upgrade_guard.traffic")
        self.rejected("unregistered")
        self.assertEqual(self.control("SELECT count(*) FROM upgrade_guard.attempts"), "0")

    def test_ambiguous_backup_stays_paused_and_redacts_errors(self):
        class TimedOut:
            def backup(self, attempt):
                raise TimeoutError("private adapter details")

        self.rejected("hold", control=self.acknowledge, app=TimedOut())
        self.assertEqual(self.control("SELECT phase FROM upgrade_guard.attempts"), "hold")
        self.assertEqual(
            self.control("SELECT request=acknowledged FROM upgrade_guard.traffic"), "t"
        )
        self.rejected("blocked", target=NEXT)

    def test_lost_acknowledgement_cannot_open_staged_database(self):
        seed(self.run_db)
        self.control("ALTER ROLE writer LOGIN")
        app = QuietFixture(self.run_db)

        def invalidate(attempt, release):
            self.assertTrue(QuietFixture.verify_release(app, attempt, release))
            self.control("UPDATE upgrade_guard.traffic SET acknowledged=NULL")
            return True

        app.verify_release = invalidate
        self.rejected("hold", control=self.acknowledge, app=app)
        self.assertEqual(app.probes, [NEW])
        self.assertEqual(
            self.control("""SELECT j.phase,d.datconnlimit,g.request IS NOT NULL,g.acknowledged IS NULL
                FROM upgrade_guard.attempts j JOIN pg_database d ON d.oid=j.candidate_oid
                JOIN upgrade_guard.traffic g ON g.db=j.db"""),
            "staged|0|t|t",
        )
        self.rejected("blocked", target=NEXT)

    def test_lost_staging_response_is_blocked_after_restart(self):
        def lost_response(query):
            result = self.acknowledge(query)
            if "SET phase='staged'" in query:
                raise TimeoutError("rename committed but response was lost")
            return result

        seed(self.run_db)
        self.control("ALTER ROLE writer LOGIN")
        app = QuietFixture(self.run_db)
        self.rejected("hold", control=lost_response, app=app)
        self.assertEqual(app.probes, [])
        self.run_db("pg_ctl -w -m fast -l /work/server.log restart")
        self.rejected("blocked")
        self.rejected("blocked", target=NEXT)
        self.assertEqual(self.control("SELECT phase FROM upgrade_guard.attempts"), "staged")
        self.assertEqual(
            self.control("SELECT datconnlimit FROM pg_database WHERE datname='authentik'"),
            "0",
        )

    def test_lost_clear_reply_survives_restart_and_blocks_all_retries(self):
        def lost_response(query):
            result = self.acknowledge(query)
            if "SET request=NULL" in query:
                raise TimeoutError("drain request cleared but reply was lost")
            return result

        seed(self.run_db)
        self.control("ALTER ROLE writer LOGIN")
        app = QuietFixture(self.run_db)
        token = self.rejected("hold", control=lost_response, app=app)
        self.assertEqual(self.control("SELECT phase FROM upgrade_guard.attempts"), "promoted")
        self.run_db("pg_ctl -w -m fast -l /work/server.log restart")
        self.rejected("blocked")
        self.rejected("blocked", previous=NEW, target=NEXT)
        self.assertEqual(
            self.control("""SELECT replace(pause_id::text,'-',''), request IS NULL,
                acknowledged IS NULL, requested_at IS NOT NULL FROM upgrade_guard.traffic"""),
            token + "|t|t|t",
        )
        self.assertEqual(self.control("SELECT count(*) FROM upgrade_guard.attempts"), "1")

    def test_lost_resume_reply_checks_the_committed_receipt(self):
        releases = []

        def lost_response(query):
            result = self.acknowledge(query)
            if "SET last_resumed=" in query:
                releases.append(result)
                raise TimeoutError("resume committed but reply was lost")
            return result

        seed(self.run_db)
        self.control("ALTER ROLE writer LOGIN")
        output = io.StringIO()
        with redirect_stdout(output):
            success = reconcile(
                lost_response,
                QuietFixture(self.run_db),
                db="authentik",
                owner="authentik",
                writer="writer",
                previous=OLD,
                target=NEW,
            )
        self.assertTrue(success)
        self.assertEqual(releases, ["resumed"])
        event = json.loads(output.getvalue())
        self.assertEqual(event["result"], "promoted")
        self.assertEqual(
            self.control("""SELECT replace(last_resumed::text,'-','') FROM upgrade_guard.traffic
                WHERE pause_id IS NULL AND requested_at IS NULL"""),
            event["correlation"],
        )

    def test_uncommitted_resume_cannot_use_a_previous_receipt(self):
        def unavailable(query):
            if "SET last_resumed=" in query:
                raise TimeoutError("resume did not reach postgres")
            return self.acknowledge(query)

        self.control("UPDATE upgrade_guard.traffic SET last_resumed=gen_random_uuid()")
        seed(self.run_db)
        self.control("ALTER ROLE writer LOGIN")
        app = QuietFixture(self.run_db)
        app.healthy = lambda attempt: False
        token = self.rejected("hold", control=unavailable, app=app)
        self.assertEqual(self.control("SELECT phase FROM upgrade_guard.attempts"), "quarantined")
        self.assertEqual(
            self.control("""SELECT replace(pause_id::text,'-','') FROM upgrade_guard.traffic
                WHERE request IS NULL AND acknowledged IS NULL"""),
            token,
        )
        self.rejected("blocked", previous=NEW, target=OLD)
        self.rejected("blocked", target=NEXT)

    def test_lost_promotion_response_cannot_resume_on_replay(self):
        def lost_response(query):
            result = self.acknowledge(query)
            if "UPDATE upgrade_guard.targets SET active_oid" in query:
                raise TimeoutError("promotion committed but response was lost")
            return result

        seed(self.run_db)
        self.control("ALTER ROLE writer LOGIN")
        self.rejected("hold", control=lost_response, app=QuietFixture(self.run_db))
        self.assertEqual(self.control("SELECT release FROM upgrade_guard.targets"), NEW)
        self.assertEqual(self.control("SELECT phase FROM upgrade_guard.attempts"), "promoted")
        self.rejected("blocked")
        self.assertEqual(
            self.control("SELECT request=acknowledged FROM upgrade_guard.traffic"), "t"
        )


if __name__ == "__main__":
    unittest.main()
