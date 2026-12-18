import hashlib
import uuid
from unittest import TestCase
from unittest.mock import patch

import test_discord_lease as fixtures
from test_discord_lease import APPROVER_ID, MESSAGE_ID, relay


class ExpiredUniFi(TestCase):
    def setUp(self):
        self.fx = fixtures.DiscordLeaseTests()
        self.fx.setUp()
        self.addCleanup(self.fx.doCleanups)
        self.fx.clock.now = relay._DIAGNOSTIC_DEADLINE + 3600
        self.access = relay.TimedAccess(self.fx.store, self.fx.poll, scope="unifi-mcp")
        self.row = dict(id=self.fx.id, deadline=relay._DIAGNOSTIC_DEADLINE, scope=self.access.scope)
        self.fx.message["poll"]["question"]["text"] = self.fx.poll.question(self.row)
        self.fx.message["poll"]["results"]["is_finalized"] = True
        with self.fx.store.connect() as db:
            db.execute("UPDATE discord_access_windows SET spec_hash=?,deadline=?,message_id=?,closed=1",
                       (self.access.fingerprint, self.row["deadline"], MESSAGE_ID))
        digest = hashlib.sha256(self.fx.id[-6:].encode()).hexdigest()
        self.enterContext(patch.object(relay, "_DIAGNOSTIC_SUFFIX", digest))
        self.api = self.enterContext(patch.object(self.fx.poll, "discord", side_effect=self.fx.discord))

    def snapshot(self):
        with self.fx.store.connect() as db:
            return [tuple(r) for r in db.execute("SELECT * FROM discord_access_windows")]

    def test_only_aggregate_status_and_gets(self):
        before = self.snapshot()
        for users, status in [([], "empty"), ([{"id": MESSAGE_ID}], "unmatched"),
                              ([{"id": APPROVER_ID}], "matched"), ([None], "unavailable")]:
            self.fx.votes[8] = users
            with patch("builtins.print") as log:
                relay.report_expired_unifi(self.access)
                log.assert_called_once_with("expired_unifi_diagnostic result=" + status, flush=True)
        self.assertTrue(all(c.args[0] == "GET" for c in self.api.call_args_list))
        self.assertEqual(before, self.snapshot())

    def test_ignores_other_requests_and_active_windows(self):
        with patch.object(relay, "_DIAGNOSTIC_SUFFIX", "other"):
            self.assertEqual(relay.expired_unifi_result(self.access), "unavailable")
        self.assertEqual(relay.expired_unifi_result(self.fx.timed), "unavailable")
        with self.fx.store.connect() as db:
            db.execute("UPDATE discord_access_windows SET closed=0")
        self.assertEqual(relay.expired_unifi_result(self.access), "unavailable")
        self.api.assert_not_called()

    def test_same_window_filters_before_checking_uniqueness(self):
        # Force distinct UUIDs with different, then identical, suffixes.
        target = self.fx.id
        other = str(uuid.UUID(int=uuid.UUID(target).int ^ 1))
        same_suffix = str(uuid.UUID(int=uuid.UUID(target).int ^ (1 << 100)))

        def add_closed(request_id, message_id):
            with self.fx.store.connect() as db:
                db.execute("""
                    INSERT INTO discord_access_windows(id,idem,spec_hash,deadline,message_id,closed)
                    VALUES (?,?,?,?,?,1)
                """, (request_id, str(uuid.uuid4()), self.access.fingerprint, self.row["deadline"], message_id))

        add_closed(other, "100000000000000010")
        self.assertEqual(relay.expired_unifi_result(self.access), "empty")
        self.api.reset_mock()
        add_closed(same_suffix, "100000000000000011")
        self.assertEqual(relay.expired_unifi_result(self.access), "unavailable")
        self.api.assert_not_called()

    def test_error_is_redacted(self):
        self.api.side_effect = RuntimeError("private detail")
        with patch("builtins.print") as log:
            relay.report_expired_unifi(self.access)
            log.assert_called_once_with("expired_unifi_diagnostic result=unavailable", flush=True)
