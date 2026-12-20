"""Only synthetic markers. No connector, vault, API credentials or live Loki."""
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from test_identity import feed, KEY

CUT = 1797746400
END = (CUT + 45) * feed.SECOND
OC = "open_connector"
OP = ("onepassword_homelab", "onepassword_lumose", "onepassword_eso")
ACTIONS = ("action_completed", "action_failed", "action_cancelled", "action_rejected",
           "audit_failure", "http_denied", "http_failure", "probe_ok", "probe_failed")
ACCESS = ("read_ok", "write_ok", "access_denied", "request_failed", "probe_ok", "probe_failed")
PRIVATE = "synthetic-private-marker"


def series(action, count="1", seconds=CUT):
    return dict(metric=dict(inf_result=action), values=[[seconds, count]])


def connector_cases():
    for source in (OC, *OP):
        actions = ACTIONS if source == OC else ACCESS
        first = 100550 if source == OC else 100560
        rows, _, bad = feed.connector_batch(source, [series(a) for a in actions], END)
        assert not bad and len(rows) == len(actions)
        for index, row in enumerate(rows):
            yield row, str(first + index)


class Connect(unittest.TestCase):
    def test_closed_windows_and_replay(self):
        self.assertEqual(feed.bucket_end(END), CUT*feed.SECOND)
        self.assertEqual(set(ACTIONS), feed.RUNTIME)
        self.assertEqual(set(ACCESS), feed.CONNECT)
        rows = [r for r, _ in connector_cases()]
        self.assertEqual(len(rows), len({r["event"] for r in rows}))
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "journal"
            self.assertEqual(feed.Journal(path).commit(rows, END), len(rows))
            later = [r | dict(minute_count="2") for r in rows]
            self.assertEqual(feed.Journal(path).commit(later, END+feed.MINUTE), 0)
            for line in path.read_text().splitlines():
                row = json.loads(line)["identity"]
                self.assertEqual(row["minute_count"], "1")
                self.assertEqual(set(row), {"source", "action", "observed_ns", "minute_count", "event"})

    def test_reject_extra_fields_and_untrusted_keys_before_append(self):
        good = next(connector_cases())[0]
        for extra in (dict(subject="b"*64), dict(reference="c"*64), dict(event="a"*64), dict(raw=PRIVATE),
                      dict(observed_ns=str(END)), dict(action="read_ok"), dict(source=OP[0]),
                      dict(minute_count="0"), dict(minute_count="1000000"), dict(minute_count="1\n"),
                      dict(minute_count=PRIVATE), dict(minute_count=True)):
            with tempfile.TemporaryDirectory() as temp:
                path = Path(temp) / "journal"
                with self.assertRaises(ValueError):
                    feed.Journal(path).commit([good, good | extra], END)
                self.assertFalse(path.exists())

    def test_matrix_boundary(self):
        good = series("read_ok")
        for matrix in ([good, good], [series("action_completed")], [series(PRIVATE)],
                       [series("read_ok", seconds=CUT+60)], [series("read_ok", seconds=CUT-240)],
                       [series("read_ok", seconds=CUT-1)], [series("read_ok", count="1.5")],
                       [good | dict(metric={"inf_result": "read_ok", "item": PRIVATE})]):
            with self.assertRaises(ValueError):
                feed.connector_batch(OP[0], matrix, END)
        self.assertEqual(feed.connector_batch(OP[0], [], END), ([], 0, 1))
        rows, n, bad = feed.connector_batch(OP[0], [series("unknown"), good,
                                                    series("probe_ok", seconds=CUT-60)], END)
        self.assertEqual((len(rows), n, bad), (1, 2, 1))
        self.assertEqual(rows[0]["action"], "read_ok")
        self.assertEqual(feed.connector_batch(OP[0], [series("probe_failed")], END)[2], 1)

    def test_poll_never_echoes_input_and_preserves_other_feeds(self):
        def responses(source, end):
            if source == OC:
                return [series("probe_ok"), series("action_completed", "3")]
            if source == OP[0]:
                return [series("probe_ok"), series(PRIVATE)]
            if source == OP[1]:
                raise ValueError(PRIVATE)
            if source == OP[2]:
                return [series("probe_ok"), series("read_ok", "632")]
            return []

        output = io.StringIO()
        with patch.object(feed, "query", side_effect=responses), patch.object(feed, "send", return_value=0) as send, \
                patch.object(feed.time, "time_ns", return_value=END+5*feed.SECOND), \
                patch.dict(feed.os.environ, CONNECTOR_AUDIT="enabled", OPENBAO_AUDIT="enabled"), \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            self.assertFalse(feed.poll(KEY))
            self.assertEqual(send.call_count, 5)
            self.assertEqual(send.call_args.args[0][-1]["minute_count"], "632")
            self.assertNotIn(PRIVATE, output.getvalue() + str(send.call_args_list))
            send.reset_mock()
            with patch.dict(feed.os.environ, CONNECTOR_AUDIT="disabled"):
                self.assertTrue(feed.poll(KEY))
                self.assertEqual(send.call_count, 3)

    def test_only_aggregate_queries(self):
        for source in (OC, *OP):
            query = feed.QUERIES[source]
            self.assertTrue(query.startswith("sum by (inf_result) (count_over_time("))
            self.assertTrue(query.endswith(" | keep inf_result [1m]))"))
            self.assertIn('pod=~"', query)
            for secret in ("token", "authorization", "inputSummary", "outputSummary", "executionId", "connectionId"):
                self.assertNotIn(secret, query)
            with patch.object(feed.http.client, "HTTPConnection") as http:
                response = http.return_value.getresponse.return_value
                response.status = 200
                for kind in ("streams", "vector"):
                    response.read.return_value = json.dumps(
                        dict(status="success", data=dict(resultType=kind, result=[PRIVATE]))).encode()
                    with self.assertRaises(ValueError):
                        feed.query(source, END)
                self.assertIn("step=60", http.return_value.request.call_args.args[1])

    @unittest.skipUnless(os.environ.get("LOGCLI"), "set LOGCLI to run Loki's local stdin pipeline")
    def test_logql_with_synthetic_secrets(self):
        def check(source, fixtures):
            query = feed.QUERIES[source]
            pipeline = query.split('"}', 1)[1].removesuffix(" [1m]))")
            logs = [dict(token=PRIVATE, data={"password": PRIVATE}, **record) for record, _ in fixtures]
            cmd = [os.environ["LOGCLI"], "query", "--stdin", "--quiet", "-o", "raw",
                   '{job="stdin"}' + pipeline + ' | line_format `{{.inf_result}}`']
            result = subprocess.run(cmd, input="".join(json.dumps(r)+"\n" for r in logs),
                                    capture_output=True, text=True, check=True, timeout=15)
            self.assertNotIn(PRIVATE, result.stdout + result.stderr)
            self.assertCountEqual(result.stdout.splitlines(), [a for _, a in fixtures if a])

        def request(status, path="/health"):
            return dict(msg="runtime request completed", status=status, path=path, method="GET", cancelled=False)

        check(OC, [
            (dict(msg="action run completed", auditPersisted=True, ok=True, actionId=PRIVATE), "action_completed"),
            (dict(msg="action run failed", auditPersisted=False, ok=False, errorCode=PRIVATE), "action_failed"),
            (dict(msg="action run cancelled", auditPersisted=True, ok=False), "action_cancelled"),
            (dict(msg="action run rejected"), "action_rejected"),
            (dict(msg="run audit persistence failed"), "audit_failure"),
            (dict(msg="run audit retention failed"), "audit_failure"),
            (dict(msg="action run completed", ok=False), "unknown"),
            (dict(msg="runtime request completed", path=PRIVATE), "unknown"),
            (request("5"+PRIVATE, PRIVATE), "unknown"), (request(600), "unknown"),
            (request(401, PRIVATE), "http_denied"), (request(503, PRIVATE), "http_failure"),
            (request(200, PRIVATE), None), (request(200), "probe_ok"), (request(503), "probe_failed"),
        ])
        for source in OP:
            fixtures = []
            for method, path, status, result in (
                    ("GET", "/health", "200: OK", "probe_ok"),
                    ("GET", "/heartbeat", "503: Service Unavailable", "probe_failed"),
                    ("GET", "/v1/vaults/", "200: OK", "read_ok"),
                    ("POST", "/v1/vaults/", "201: Created", "write_ok"),
                    ("PATCH", "/v1/vaults/", "403: Forbidden", "access_denied"),
                    ("GET", "/v1/vaults/", "401: Unauthorized", "access_denied"),
                    ("DELETE", "/v1/vaults/", "404: Not Found", "request_failed"),
                    ("GET", "/unexpected", "200: OK", "unknown")):
                if path.startswith("/v1/"):
                    path += PRIVATE + "?title=" + PRIVATE
                fixtures.append((dict(log_message=f"{PRIVATE} {method} {path} completed ({status}) in 2.1ms"), result))
            check(source, fixtures)
