"""Synthetic INF-01 adapter contract. No source log parsing, credentials or live delivery."""
import hmac
import secrets
import unittest
from uuid import UUID

ACTIONS = {
    "authentik": {"login_failed", "login", "logout"},
    "warpgate": {"requested", "approved", "denied", "started", "ended", "revoked"},
    "openbao": {"admin_allowed", "admin_denied"},
    "connector": {"approved", "denied", "expired", "revoked"},
    "connect": {"service_denied", "configuration_changed"},
}


def project(source, row, key):
    """Only non-bearer references from a trusted synthetic adapter are inputs."""
    if type(source) is not str or source not in ACTIONS or type(row) is not dict:
        raise ValueError("invalid envelope")
    lifecycle = source in ("warpgate", "connector")
    fields = {"event", "action", "actor", "second"}
    if lifecycle:
        fields.add("change")
    if (row.keys() != fields or type(row["action"]) is not str or row["action"] not in ACTIONS[source]
            or type(row["second"]) is not int or row["second"] <= 0):
        raise ValueError("invalid envelope")

    def tag(kind):
        value = row[kind]
        if type(value) is not UUID or not value.int:
            raise ValueError("invalid audit reference")
        return hmac.digest(key, f"inf01/{source}/{kind}/".encode() + value.bytes, "sha256").hex()

    result = dict(source=source, second=row["second"], action=row["action"], event=tag("event"))
    if row["actor"] is not None:
        result["actor"] = tag("actor")
    if lifecycle:
        result["change"] = tag("change")
    return result


def warnings(age, expected, indexed, rejected=0):
    """Compare source-specific sets of unique pseudonymous event IDs after replay."""
    issues = set()
    if age is None or not 0 <= age <= 300:
        issues.add("stale")
    if rejected:
        issues.add("rejected")
    if expected is None or indexed is None:
        issues.add("unavailable")
    elif set(expected) != set(indexed):
        issues.add("mismatch")
    return issues


class Contract(unittest.TestCase):
    def setUp(self):
        self.key = secrets.token_bytes(32)
        self.row = dict(event=UUID(int=1), actor=UUID(int=2), second=100, action="login_failed")

    def test_failed_access_and_unknown_subject(self):
        failure = project("authentik", self.row | dict(actor=None), self.key)
        self.assertEqual(set(failure), {"source", "second", "action", "event"})
        self.assertEqual(failure["action"], "login_failed")
        self.assertNotIn(str(self.row["event"]), str(failure))

    def test_approval_use_and_revocation_are_distinct(self):
        rows = []
        for i, action in enumerate(("requested", "approved", "started", "ended", "revoked")):
            row = dict(self.row, action=action, event=UUID(int=i+10), second=100+i,
                       actor=UUID(int=3 if action == "approved" else 2), change=UUID(int=4))
            rows.append(project("warpgate", row, self.key))
        self.assertEqual([r["action"] for r in rows], ["requested", "approved", "started", "ended", "revoked"])
        self.assertEqual(len({r["change"] for r in rows}), 1)
        self.assertEqual(len({r["event"] for r in rows}), 5)
        self.assertNotEqual(rows[1]["actor"], rows[2]["actor"])
        self.assertNotIn("revoked", [r["action"] for r in rows[:-1]])
        self.assertEqual(rows[-1]["action"], "revoked")
        other = project("warpgate", row | dict(change=UUID(int=5)), self.key)
        self.assertNotEqual(other["change"], rows[0]["change"])

    def test_source_and_purpose_separation(self):
        actors = set()
        for source, actions in ACTIONS.items():
            for action in actions:
                row = self.row | dict(action=action, actor=self.row["event"])
                if source in ("warpgate", "connector"):
                    row["change"] = row["event"]
                event = project(source, row, self.key)
                self.assertEqual(project(source, row, self.key), event)
                self.assertNotEqual(event["actor"], event["event"])
                self.assertNotEqual(event["actor"], event.get("change"))
                actors.add(event["actor"])
        self.assertEqual(len(actors), len(ACTIONS))

    def test_reject_unexpected_input_without_echo(self):
        for field in ("password", "token", "session", "path", "body", "command", "actor", "event", "action"):
            with self.assertRaisesRegex(ValueError, "^invalid (envelope|audit reference)$"):
                project("authentik", self.row | {field: "private-marker"}, self.key)
        for bad in (dict(action=[]), dict(second=True), dict(event=UUID(int=0))):
            with self.assertRaises(ValueError):
                project("authentik", self.row | bad, self.key)
        with self.assertRaises(ValueError):
            project("connector", self.row | dict(action="approved"), self.key)
        with self.assertRaises(ValueError):
            project("authentik", self.row | dict(action="approved"), self.key)

    def test_heartbeat_and_reconciliation(self):
        self.assertEqual(warnings(300, [], []), set())
        self.assertEqual(warnings(301, [], []), {"stale"})
        self.assertEqual(warnings(None, None, []), {"stale", "unavailable"})
        self.assertEqual(warnings(1, ["a"], ["b"], 1), {"mismatch", "rejected"})
        self.assertEqual(warnings(1, ["a", "b"], ["a"]), {"mismatch"})
        self.assertEqual(warnings(1, ["a", "b"], ["a", "a", "b"]), set())


if __name__ == "__main__":
    unittest.main()
