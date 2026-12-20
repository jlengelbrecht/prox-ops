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


BAO = dict(app="openbao", namespace="openbao", container="openbao", pod="openbao-0")
ISSUED = dict(auth=dict(client_token="private-marker", entity_id=USER))


def bao_pair(i=0, path="private-marker", op="update", error=None, result=None):
    req = dict(path=path, operation=op, namespace=dict(id="private-marker"), id=str(UUID(int=42+i)),
               data={"credential": "private-marker"})
    auth = dict(entity_id=USER, policy_results={"allowed": True})
    first = dict(type="request", request=req)
    second = dict(type="response", request=req, auth=auth, response=result if result is not None else
                  dict(data={"value": "private-marker"}), error=error)
    return [[str(NOW-1), json.dumps(first)], [str(NOW), json.dumps(second)]]


def batch(values, end=NOW):
    return feed.bao_batch([dict(stream=BAO, values=values)], end, KEY)


def bao_cases():
    inputs = [
        dict(path="auth/demo/login", result=ISSUED),
        dict(path="auth/demo/login", error="private-marker"),
        dict(path="auth/token/renew-self", result=ISSUED),
        dict(path="auth/token/renew-self", error="private-marker"),
        dict(error="permission denied"), dict(error="private-marker"),
        dict(path="auth/token/revoke-self"), dict(path="sys/policies/acl/private-marker"),
        dict(op="delete"), dict(op="list"), dict(op="help"),
    ]
    return [batch(bao_pair(i, **args))[0][0] for i, args in enumerate(inputs)]


def wg_audit(i, offset, login=False, entity=USER, address="private-address", policy="openbao-warpgate",
             accessor=None, namespace="private-marker"):
    path = "auth/kubernetes/login" if login else "auth/token/renew-self"
    issued = dict(auth=dict(client_token="private-marker", entity_id=entity, accessor=accessor or "fresh"))
    first, last = bao_pair(i, path=path, error=None if login else "expired", result=issued if login else None)
    req, resp = json.loads(first[1]), json.loads(last[1])
    for record in (req, resp):
        record["request"]["namespace"]["id"] = namespace
        record["request"]["remote_address"] = address
    resp["auth"].update(entity_id=entity, policies=[policy], accessor=accessor or "old")
    when = NOW + offset * feed.SECOND
    return [[str(when - 1), json.dumps(req)], [str(when), json.dumps(resp)]]


def missed_case():
    values = wg_audit(1, 0) + wg_audit(2, 121, login=True)
    rows, _, bad = batch(values, NOW + 121 * feed.SECOND)
    if bad:
        raise ValueError
    return next(r for r in rows if r["action"] == feed.MISSED)


class Recovery(unittest.TestCase):
    def test_matching_deadline(self):
        failure = wg_audit(1, 0)
        for delay in (1, 119, 120):
            login = wg_audit(2, delay, login=True)
            rows, _, bad = batch(login + failure + login, NOW+240*feed.SECOND)
            self.assertEqual(bad, 0)
            self.assertEqual([r["action"] for r in rows], ["renew_error", "login_issued"])
        rows, _, bad = batch(failure, NOW+119*feed.SECOND)
        self.assertEqual((len(rows), bad), (1, 0))
        self.assertEqual(missed_case()["observed_ns"], str(NOW+120*feed.SECOND))

    def test_pending_login_defers_only_decisions_it_could_change(self):
        failure = wg_audit(1, 0)
        other = wg_audit(2, 121, login=True, entity=ROLE)
        request, response = wg_audit(3, 119, login=True)
        pending = failure + other + [request]
        for delay, extra, gaps in [(130, [], 0), (155, [response], 0), (181, [], 1)]:
            rows, _, bad = batch(pending + extra, NOW+delay*feed.SECOND)
            self.assertEqual(bad, gaps)
            self.assertNotIn(feed.MISSED, [r["action"] for r in rows])
        rows, _, bad = batch(failure+other+wg_audit(4, 122, login=True)[:1], NOW+130*feed.SECOND)
        self.assertEqual(bad, 0)
        self.assertIn(missed_case(), rows)

    def test_mismatches_and_scope(self):
        failure = wg_audit(1, 0)
        later = wg_audit(3, 130, login=True, entity=ROLE)
        for args in (dict(entity=ROLE), dict(address="other"), dict(accessor="old"),
                     dict(policy="other"), dict(namespace="other")):
            wrong = wg_audit(2, 1, login=True, **args)
            rows, _, bad = batch(failure+wrong+later, NOW+150*feed.SECOND)
            self.assertEqual(bad, 0)
            self.assertIn(missed_case(), rows)
        for delay in (-10, 0, 121):
            wrong = wg_audit(2, delay, login=True)
            self.assertIn(missed_case(), batch(failure+wrong+later, NOW+150*feed.SECOND)[0])
        other = wg_audit(1, 0, policy="other")
        self.assertNotIn(feed.MISSED, [r["action"] for r in batch(other+later, NOW+150*feed.SECOND)[0]])

    def test_no_page_on_ambiguous_windows(self):
        failure = wg_audit(1, 0)
        late = wg_audit(2, 121, login=True)
        for values in (failure, wg_audit(1, 0, address="")+late, failure+wg_audit(2, 1, login=True, entity=None)+late,
                       failure+late+[[str(NOW), "malformed"]], failure+late+bao_pair(3)[:1],
                       failure+late+sum([bao_pair(i) for i in range(4, 66)], [])):
            rows, _, bad = batch(values, NOW+200*feed.SECOND)
            self.assertGreater(bad, 0)
            self.assertIn("renew_error", [r["action"] for r in rows])
            self.assertNotIn(feed.MISSED, [r["action"] for r in rows])

    def test_unresolved_self_renewal_uses_only_verified_prior_read(self):
        token = "hmac-sha256:" + "b"*64
        end = NOW+200*feed.SECOND
        failure = wg_audit(1, 0)
        for item in failure:
            record = json.loads(item[1])
            record.pop("auth", None)
            record["request"]["client_token"] = token
            item[1] = json.dumps(record)

        def history(offset=-330, address="private-address", accessor="old", digest=token, i=8):
            pair = bao_pair(i, op="read")
            for index, item in enumerate(pair):
                record = json.loads(item[1])
                record["request"].update(remote_address=address, client_token=digest)
                if index:
                    record["auth"].update(policies=["openbao-warpgate"], accessor=accessor)
                item[:] = [str(NOW+offset*feed.SECOND+index-1), json.dumps(record)]
            return pair

        late = wg_audit(2, 125, login=True)
        with patch.object(feed, "query", return_value=[dict(stream=BAO, values=history())]) as lookup:
            rows, _, bad = batch(failure+late, end)
            self.assertEqual((bad, len(rows)), (0, 3))
            self.assertIn(missed_case(), rows)
            self.assertNotIn(token, json.dumps(rows))
            self.assertNotIn("subject", rows[0])
            lookup.assert_called_once_with("openbao", end, window=feed.WINDOW+feed.HISTORY)
            rows, _, bad = batch(failure+wg_audit(2, 120, login=True), end)
            self.assertEqual((bad, len(rows)), (0, 2))
        for prior in ([], history(-601), history(1), history(address="other"), history(digest="opaque"),
                      history()[:1], history()+history(i=9, accessor="different")):
            with patch.object(feed, "query", return_value=[dict(stream=BAO, values=prior)]):
                rows, _, bad = batch(failure+late, end)
                self.assertEqual((bad, len(rows)), (1, 2))
                self.assertNotIn(feed.MISSED, [r["action"] for r in rows])

        with patch.object(feed, "query", side_effect=TimeoutError) as lookup:
            values = failure+wg_audit(3, 1, entity=ROLE)+late
            rows, _, bad = batch(values, end)
            self.assertEqual(bad, 1)
            self.assertEqual([r["action"] for r in rows], ["renew_error", "renew_error", feed.MISSED, "login_issued"])
            self.assertEqual(rows[2]["reference"], rows[1]["event"])
            lookup.assert_called_once()
        with patch.object(feed, "query") as lookup:
            failure[1][1] = failure[1][1].replace(token, "opaque")
            self.assertEqual(batch(failure+late, end)[2], 1)
            lookup.assert_not_called()

    def test_replay_and_journal_restart(self):
        end = NOW+200*feed.SECOND
        rows, _, bad = batch(wg_audit(1, 0)+wg_audit(2, 121, login=True), end)
        self.assertEqual(bad, 0)
        finding = missed_case()
        self.assertEqual(rows[1], finding)
        self.assertEqual(finding["reference"], rows[0]["event"])
        self.assertNotEqual(finding["event"], finding["reference"])
        self.assertEqual(set(finding), {"action", "source", "event", "reference", "observed_ns"})
        for marker in ("private-marker", USER, "private-address", "old", "fresh", "openbao-warpgate"):
            self.assertNotIn(marker, json.dumps(rows))
        for bad in [finding | dict(reference=""), finding | dict(subject="a"*64),
                    {k: v for k, v in finding.items() if k != "reference"}]:
            with self.assertRaises(ValueError):
                feed.validate(bad, end)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/"events.json"
            self.assertEqual(feed.Journal(path).commit(rows, end), 3)
            journal = feed.Journal(path)
            self.assertEqual(journal.commit(rows, end+feed.SECOND), 0)
            self.assertEqual(journal.latest["openbao"], NOW//feed.SECOND+121)
            metrics = Path(folder)/"identity.prom"
            journal.publish(metrics)
            self.assertIn(f"wazuh_identity_warpgate_missed_seconds {NOW//feed.SECOND+120}\n", metrics.read_text())


class OpenBao(unittest.TestCase):
    def test_projection(self):
        rows = bao_cases()
        self.assertEqual([r["action"] for r in rows], list(feed.BAO_ACTIONS))
        self.assertEqual(len({r["event"] for r in rows}), len(rows))
        for row in rows:
            self.assertEqual(row["source"], "openbao")
            self.assertEqual("subject" in row, row["action"] not in {"denied", "login_error", "renew_error", "operation_error"})
            for field in ("reference", "path", "data", "accessor", "request", "response"):
                with self.assertRaises(ValueError):
                    feed.validate(row | {field: "f"*64}, NOW)
        for marker in ("private-marker", USER, str(UUID(int=42)), "client_token", "credential"):
            self.assertNotIn(marker, json.dumps(rows))
        for bad in (rows[0] | dict(action="login"), rows[1] | dict(subject="a"*64)):
            with self.assertRaises(ValueError):
                feed.validate(bad, NOW)
        self.assertNotEqual(rows[0]["subject"], sample("TargetSessionStarted1")["subject"])

    def test_wrapped_denial(self):
        first, last = bao_pair(error="2 errors occurred:\n\t* permission denied\n\t* invalid token\n\n")
        record = json.loads(last[1])
        del record["auth"]
        for error, action in [(record["error"], "denied"), ("1 error occurred:\n\t* permission denied\n", "denied"),
                              ("2 errors occurred:\n\t* permission denied elsewhere\n\t* invalid token", "operation_error"),
                              ("permission denied by plugin", "operation_error")]:
            rows, _, bad = batch([first, [last[0], json.dumps(record | dict(error=error))]])
            self.assertEqual((bad, rows[0]["action"]), (0, action))
            self.assertNotIn("subject", rows[0])

    def test_label_rejection_reports_gap(self):
        for key in BAO:
            missing = BAO.copy()
            del missing[key]
            for invalid in (missing, BAO | {key: "wrong"}):
                streams = [dict(stream=BAO, values=bao_pair()), dict(stream=invalid, values=bao_pair(1))]
                with patch.object(feed, "query", side_effect=[[], [], streams]), patch.object(feed, "send") as send, \
                        patch.object(feed.time, "time_ns", return_value=NOW+5*feed.SECOND), \
                        patch.dict(feed.os.environ, OPENBAO_AUDIT="enabled"), contextlib.redirect_stdout(io.StringIO()):
                    self.assertFalse(feed.poll(KEY))
                    send.assert_called_with([], gap="openbao")

    def test_no_content_and_untrusted_payload(self):
        for body in ({}, {"response": None}, {"response": {}}):
            record = {"auth": {"policy_results": {"allowed": True}}, **body}
            self.assertEqual(feed.bao_action("auth/token/revoke-self", "update", record), ("revoke_response", None))
            self.assertEqual(feed.bao_action("private-marker", "delete", record), ("write_response", None))
            with self.assertRaises(ValueError):
                feed.bao_action("auth/demo/login", "update", record)
            with self.assertRaises(ValueError):
                feed.bao_action("private-marker", "delete", body)
        for field in ("error", "errors", "http_status_code"):
            rows, _, bad = batch(bao_pair(op="read", result={"data": {field: "private-marker"}}))
            self.assertEqual(bad, 0)
            self.assertEqual(rows[0]["action"], "read_response")
            self.assertIn("subject", rows[0])

    def test_pairing_and_margins(self):
        first, last = bao_pair()
        normal = batch([first, last])[0]
        self.assertEqual(batch([last, first, first, last]), (normal, 4, 0))
        self.assertEqual(batch([first, last], NOW+feed.WINDOW), (normal, 2, 0))
        self.assertEqual(batch([last], NOW+feed.WINDOW+1), ([], 1, 0))
        self.assertEqual(batch([first]), ([], 1, 0))
        self.assertEqual(batch([first], NOW+feed.GRACE), ([], 1, 1))
        conflict = bao_pair(error="private-marker")[1]
        for bad in ([last], [first, last, conflict], [first, bao_pair(path="other")[1]],
                    [first, bao_pair(op="read")[1]], [[str(NOW+1), first[1]], last],
                    [[str(NOW-feed.GRACE-1), first[1]], last], [first, [str(NOW), last[1][:-1]+',"type":"response"}']],
                    bao_pair(path="auth/demo/login"), bao_pair(path="auth/token/renew-self", result={}),
                    bao_pair(result={"auth": []}), bao_pair(op="read", result={}), bao_pair(error=123)):
            rows, _, bad_count = batch(bad)
            self.assertFalse(rows)
            self.assertGreater(bad_count, 0)
        self.assertFalse(batch([first,last]*129)[0])
        split = [dict(stream=BAO, values=[first]), dict(stream=BAO | dict(pod="openbao-1"), values=[last])]
        self.assertEqual(feed.bao_batch(split, NOW, KEY), ([], 2, 1))
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "events.json"
            self.assertEqual(feed.Journal(path).commit(normal, NOW), 1)
            self.assertEqual(feed.Journal(path).commit(normal, NOW+feed.SECOND), 0)

    def test_limits_and_rollback(self):
        def streams(source, end):
            return [] if source != "openbao" else [dict(stream=BAO, values=values)]
        out = io.StringIO()
        with patch.object(feed, "query", side_effect=streams), patch.object(feed, "send", return_value=0) as send, \
                contextlib.redirect_stdout(out), patch.object(feed.time, "time_ns", return_value=NOW+5*feed.SECOND), \
                patch.dict(feed.os.environ, OPENBAO_AUDIT="enabled"):
            values = sum([bao_pair(i) for i in range(64)], [])
            self.assertTrue(feed.poll(KEY))
            self.assertEqual(len(send.call_args.args[0]), 64)
            values.extend(bao_pair(64))
            self.assertFalse(feed.poll(KEY))
            self.assertEqual(send.call_args.kwargs["gap"], "openbao")
            values = [[str(NOW), "private-marker"]]
            self.assertFalse(feed.poll(KEY))
            self.assertEqual(send.call_args.kwargs["gap"], "openbao")
            self.assertNotIn("private-marker", out.getvalue())
            send.reset_mock()
            feed.os.environ["OPENBAO_AUDIT"] = "disabled"
            self.assertTrue(feed.poll(KEY))
            self.assertEqual(send.call_count, 2)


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
            self.assertEqual(path.with_suffix(".prom").read_text().count("wazuh_identity_latest_seconds"), 7)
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
        flag, = [e["value"] for e in pod["containers"][0]["env"] if e["name"] == "OPENBAO_AUDIT"]
        self.assertIn(flag, ("enabled", "disabled"))
        connector, = [e["value"] for e in pod["containers"][0]["env"] if e["name"] == "CONNECTOR_AUDIT"]
        self.assertIn(connector, ("enabled", "disabled"))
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
