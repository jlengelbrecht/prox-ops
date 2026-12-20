"""Real INF-01 adapters with invented source-local references only."""
import contextlib
import http.client
import io
import json
from pathlib import Path
import secrets
import importlib.util
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch
from uuid import UUID

import yaml
from test_krt import APP, lab_identity

spec = importlib.util.spec_from_file_location("feed", APP / "identity.py")
feed = importlib.util.module_from_spec(spec)
spec.loader.exec_module(feed)

KEY = secrets.token_bytes(64)
NOW = 1797735600000000000
SESSION, USER, ROLE = [str(UUID(int=i)) for i in (1, 2, 3)]
AK = dict(app="authentik", namespace="security", container="server", pod="authentik-server-6789cdbcdb-bhxj4")
WG = dict(app="warpgate", namespace="access", container="warpgate", pod="warpgate-6789cdbcd-bhxj4")
AUTH = dict(event="Created Event", logger="authentik.events.models", action="login",
            user=dict(pk=912, username="private-marker"), context={"token": "private-marker"})


def wg(kind, approved=True):
    message = feed.WARPGATE[kind][0]
    ref = "session_id" if kind.startswith("Target") else "session"
    fields = f'{ref}={SESSION} user_id={USER} username=private-marker'
    if "Role" in kind:
        field = "admin_role_id" if kind.startswith("Admin") else "role_id"
        fields = f'grantee_id={USER} {field}={ROLE} role_name=private-marker'
    if kind == "SessionApprovalResolved1":
        fields += f' kind=Admin resolved_by=private-marker approved={str(approved).lower()}'
    return f'19.12.2026 22:15:01  INFO HTTP{{session={SESSION}}}: audit: {message} _type="{kind}" {fields} related_users="private-marker"'


def sample(kind, approved=True):
    if kind in feed.AUTHENTIK_ACTIONS:
        return feed.project("authentik", AK, str(NOW), json.dumps(AUTH | dict(action=kind)), KEY)
    return feed.project("warpgate", WG, str(NOW), wg(kind, approved), KEY)


def cases():
    return [sample(k) for k in ("login", "login_failed", "logout", "UserAuthenticated1", "UserAuthenticationFailed1",
                                 "SessionApprovalRequested1", "SessionApprovalResolved1")] + [
        sample("SessionApprovalResolved1", False)] + [
        sample(k) for k in ("SessionApprovalTimedOut1", "TargetSessionStarted1", "TargetSessionEnded1",
                            "AccessRoleGranted1", "AccessRoleRevoked1", "AdminRoleGranted1", "AdminRoleRevoked1")]


class Identity(unittest.TestCase):
    def test_projection(self):
        rows = cases()
        self.assertEqual({r["action"] for r in rows}, feed.AUTHENTIK_ACTIONS | feed.ACTIONS)
        for row in rows:
            feed.validate(row, NOW)
            for marker in (SESSION, USER, ROLE, "private-marker", "username", "context", "session_id"):
                self.assertNotIn(marker, json.dumps(row))
            for bad in (dict(unexpected="secret"), dict(event="a"), dict(observed_ns="0"), dict(source="other")):
                with self.assertRaises(ValueError):
                    feed.validate(row | bad, NOW)
        self.assertNotIn("subject", rows[1])
        self.assertNotIn("subject", rows[4])
        self.assertEqual(rows[5]["reference"], rows[6]["reference"])
        self.assertEqual(rows[9]["reference"], rows[10]["reference"])
        self.assertNotEqual(rows[6]["reference"], rows[9]["reference"])
        self.assertEqual(rows[13]["reference"], rows[14]["reference"])
        self.assertNotEqual(rows[13]["subject"], rows[13]["reference"])
        self.assertNotEqual(rows[0]["subject"], feed.project("authentik", AK, str(NOW), json.dumps(AUTH),
                                                            secrets.token_bytes(64))["subject"])

    def test_short_deployment_hashes(self):
        for labels, prefix, line in [(AK, "authentik-server", json.dumps(AUTH)), (WG, "warpgate", wg("TargetSessionStarted1"))]:
            for suffix in ("-5-bhxj4", "-56789bc-bhxj4"):
                row = feed.project(labels["app"], labels | dict(pod=prefix+suffix), str(NOW), line, KEY)
                feed.validate(row, NOW)
            for suffix in ("-123-bhxj4", "-other-56789bc-bhxj4", "-56789bcdefg-bhxj4"):
                with self.assertRaises(ValueError):
                    feed.project(labels["app"], labels | dict(pod=prefix+suffix), str(NOW), line, KEY)

    def test_wrong_origin_and_injected_data(self):
        line = wg("SessionApprovalResolved1")
        for bad in (dict(namespace="other"), dict(app="other"), dict(pod="warpgate-mcp-6789cdbcd-bhxj4"),
                    dict(container="other")):
            with self.assertRaises(ValueError):
                feed.project("warpgate", WG | bad, str(NOW), line, KEY)
        embedded = "19.12.2026 22:15:01  WARN warpgate_http: Invalid username: audit: " + \
            wg("AdminRoleGranted1").split("audit: ")[1]
        for bad in (embedded, "prefix " + line, line + "\n", line + " approved=false", line.replace("true", "maybe"),
                    line.replace("resolved", "requested"), line.replace(USER, "bad"), line + " audit: fake"):
            with self.assertRaises(ValueError):
                feed.warpgate(bad)
        with self.assertRaises(ValueError):
            feed.authentik(json.dumps(AUTH | dict(logger="other")))
        with self.assertRaises(ValueError):
            feed.authentik(json.dumps(AUTH)[:-1] + ', "action":"login_failed"}')

    def test_durable_replay(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "events.json"
            journal = feed.Journal(path)
            valid = cases()
            with self.assertRaises(ValueError):
                journal.commit([valid[0], valid[1] | dict(subject="a"*64)], NOW)
            self.assertFalse(path.exists())
            self.assertEqual(journal.commit(valid, NOW), len(valid))
            original, inode = path.read_bytes(), path.stat().st_ino
            with patch.object(feed, "JOURNAL_LIMIT", len(original)), self.assertRaises(ValueError):
                journal.commit([valid[0] | dict(event="a"*64)], NOW)
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(path.stat().st_ino, inode)
            with path.open("ab") as f:
                f.write(b'{"partial"')
            recovered = feed.Journal(path)
            self.assertEqual(recovered.commit(valid, NOW), 0)
            self.assertTrue(path.read_bytes().endswith(b"\n"))
            recovered.publish(path.with_suffix(".prom"))
            self.assertEqual(path.with_suffix(".prom").read_text().count("wazuh_identity_latest_seconds"), 2)
            with self.assertRaises(ValueError):
                recovered.commit(valid, NOW + 361 * feed.SECOND)

    def test_partial_coverage(self):
        def streams(source, end):
            if source == "authentik":
                return [{"stream": AK, "values": [[str(end), json.dumps(AUTH)]] * 65}]
            return [{"stream": WG, "values": [[str(end), "private-marker"], [str(end), wg("TargetSessionStarted1")]]}]

        out = io.StringIO()
        with patch.object(feed, "query", side_effect=streams), patch.object(feed, "send", return_value=1) as send, \
                contextlib.redirect_stdout(out):
            self.assertFalse(feed.poll(KEY))
            self.assertEqual([len(c.args[0]) for c in send.call_args_list], [64, 1])
            self.assertEqual([c.kwargs["gap"] for c in send.call_args_list], ["authentik", "warpgate"])
            self.assertNotIn("private-marker", out.getvalue())

    def test_late_rejection_then_healthy(self):
        line = "19.12.2026 22:15:01  INFO audit: Session is awaiting administrator approval " \
               f'_type="SessionApprovalRequested1" session={SESSION} user_id={USER} username=private-marker'
        self.assertEqual(feed.warpgate(line)[0], "requested")
        def streams(source, end):
            if source == "authentik":
                return []
            return [{"stream": WG, "values": [[str(end-feed.WINDOW+1), "malformed"]]}]
        with patch.object(feed, "query", side_effect=streams) as query, patch.object(feed, "send", return_value=0) as send:
            self.assertFalse(feed.poll(KEY))
            self.assertEqual(send.call_args.kwargs["gap"], "warpgate")
            query.side_effect = None
            query.return_value = []
            self.assertTrue(feed.poll(KEY))
            self.assertIsNone(send.call_args.kwargs["gap"])

    def test_tls(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            identity = lab_identity(root)
            with feed.Receiver(("127.0.0.1", 0), feed.Handler) as server:
                server.tls = identity("localhost", True)
                server.journal = feed.Journal(root / "events.json")
                worker = Thread(target=server.serve_forever, daemon=True)
                worker.start()
                try:
                    def submit(name, gap=False):
                        c = http.client.HTTPSConnection("localhost", server.server_port, context=identity(name), timeout=3)
                        try:
                            headers = {"Content-Type": "application/json"}
                            if gap:
                                headers["X-Identity-Gap"] = "warpgate"
                            c.request("POST", "/identity", json.dumps(cases()), headers)
                            reply = c.getresponse()
                            return reply.status, reply.read()
                        finally:
                            c.close()
                    with patch.object(feed.time, "time_ns", return_value=NOW), patch.object(server.journal, "publish"):
                        with self.assertRaises(OSError):
                            submit("wazuh-krt-reader.siem.svc")
                        self.assertEqual(submit(feed.CLIENT, True), (200, b"15"))
                        self.assertEqual(submit(feed.CLIENT), (200, b"0"))
                        self.assertGreater(server.journal.gaps["warpgate"], 0)
                        self.assertEqual(server.journal.gaps["authentik"], 0)
                finally:
                    server.shutdown()
                    worker.join()

    def test_isolation(self):
        import subprocess
        docs = {(d["kind"], d["metadata"]["name"]): d["spec"] for d in yaml.safe_load_all(
            subprocess.check_output(["kustomize", "build", APP])) if "spec" in d}
        reader = "wazuh-identity-reader"
        pod = docs["Deployment", reader]["template"]["spec"]
        self.assertFalse(pod["automountServiceAccountToken"])
        self.assertEqual({v["secret"]["secretName"] for v in pod["volumes"] if "secret" in v},
                         {reader, "wazuh-identity-key"})
        self.assertEqual(docs["Certificate", reader]["dnsNames"], [feed.CLIENT])
        self.assertEqual(docs["Certificate", "wazuh-identity-server"]["dnsNames"], [feed.SERVER])
        policy = docs["NetworkPolicy", reader]
        self.assertEqual(policy["ingress"], [])
        self.assertEqual({p["port"] for r in policy["egress"] for p in r["ports"]}, {53, 3100, 8447})
        ingress, = docs["NetworkPolicy", "wazuh-identity-receive"]["ingress"]
        self.assertEqual(ingress["from"], [{"podSelector": {"matchLabels": {"app.kubernetes.io/name": reader}}}])
        self.assertEqual(ingress["ports"], [{"port": 8447, "protocol": "TCP"}])
