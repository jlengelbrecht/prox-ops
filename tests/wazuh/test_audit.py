"""Exercise the exact audit contract with synthetic events only."""
import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import yaml

APP = Path(__file__).resolve().parents[2] / "kubernetes/apps/siem/wazuh/app"
spec = importlib.util.spec_from_file_location("audit", APP / "audit.py")
audit = importlib.util.module_from_spec(spec)
spec.loader.exec_module(audit)
NOW = 1797206400000000000
EVENT = dict(actor="a" * 64, auditID="00000000-0000-4000-8000-000000000123",
             apiGroup="rbac.authorization.k8s.io", resource="clusterrolebindings",
             verb="create", namespace="", subresource="", stage="ResponseComplete", code="201")


class Delivery(unittest.TestCase):
    def test_select(self):
        for patch_ in ({}, {"code": "401", "verb": "get"}, {"code": "403", "resource": "secrets"}):
            event = EVENT | patch_
            self.assertEqual(audit.select(str(NOW), event, NOW), event | {"auditTimeNs": str(NOW)})
        for patch_ in ({"code": "400"}, {"verb": "get"}, {"resource": "rolebindings"},
                       {"apiGroup": "other"}, {"code": "500"}):
            self.assertIsNone(audit.select(str(NOW), EVENT | patch_, NOW))
        for patch_ in ({"requestObject": {}}, {"actor": "username"}, {"namespace": "\n"},
                       {"stage": "ResponseStarted"}, {"code": 403}, {"auditID": "bad"}):
            with self.assertRaises(ValueError):
                audit.select(str(NOW), EVENT | patch_, NOW)
        for stamp in (str(NOW + 1), str(NOW - 361 * audit.SECOND), "NaN"):
            with self.assertRaises(ValueError):
                audit.select(stamp, EVENT, NOW)

    def test_replay_rotation_and_recovery(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "feed.json"
            journal = audit.Journal(path)
            row = audit.select(str(NOW), EVENT, NOW)
            with self.assertRaises(ValueError):
                journal.commit([row, row | {"requestURI": "forbidden"}], NOW)
            self.assertEqual(path.stat().st_size, 0)
            self.assertEqual(journal.commit([row, row], NOW), 1)
            self.assertEqual(journal.commit([row], NOW), 0)
            with path.open("ab") as out:
                out.write(b'{"partial')
            journal = audit.Journal(path)
            self.assertEqual(journal.commit([], NOW), 0)
            self.assertEqual(json.loads(path.read_bytes()), row)
            other = row | {"auditID": "00000000-0000-4000-8000-000000000124"}
            with patch.object(audit, "MAX_BODY", 1):
                self.assertEqual(journal.commit([other], NOW), 1)
            self.assertEqual(json.loads(path.read_bytes()), other)
            self.assertEqual(audit.Journal(path).commit([row, other], NOW), 0)
            with self.assertRaises(ValueError):
                journal.commit([other] * (audit.LIMIT + 1), NOW)

    def test_partial_write_then_retry_without_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "feed.json"
            journal = audit.Journal(path)
            row = audit.select(str(NOW), EVENT, NOW)
            other = row | {"auditID": "00000000-0000-4000-8000-000000000124"}
            write = audit.os.write
            with patch.object(audit.os, "write", side_effect=lambda fd, data: write(fd, data[:-8])):
                with self.assertRaises(OSError):
                    journal.commit([row, other], NOW)
            self.assertEqual(journal.commit([row, other], NOW), 1)
            self.assertEqual([json.loads(line) for line in path.read_bytes().splitlines()], [row, other])
            self.assertEqual(audit.Journal(path).commit([row, other], NOW), 0)

    def test_no_fallback_to_raw_loki_input(self):
        with patch.object(audit.http.client, "HTTPConnection") as loki, \
                patch.object(audit.http.client, "HTTPSConnection") as target, \
                patch.object(audit, "tls"), patch.object(audit.time, "time_ns", return_value=NOW + 5 * audit.SECOND):
            result = {"stream": {"job": "kubernetes-audit"}, "values": [
                [str(NOW), json.dumps(EVENT)],
                [str(NOW), json.dumps(EVENT | {"userAgent": "forbidden"})],
                [str(NOW), "not-json"],
            ]}
            response = loki.return_value.getresponse.return_value
            response.status = 200
            response.read.return_value = json.dumps({
                "status": "success", "data": {"resultType": "streams", "result": [result]}}).encode()
            reply = target.return_value.getresponse.return_value
            reply.status, reply.read.return_value = 200, b"1"
            with self.assertRaisesRegex(ValueError, "degraded"):
                audit.deliver("binding", NOW)
            self.assertEqual(loki.return_value.request.call_args.kwargs["headers"], {"X-Scope-OrgID": "1"})
            payload = target.return_value.request.call_args.args[2]
            self.assertEqual(json.loads(payload), [EVENT | {"auditTimeNs": str(NOW)}])
            response.status = 302
            with self.assertRaises(ValueError):
                audit.deliver("binding", NOW)
            self.assertEqual(target.return_value.request.call_count, 1)

    def test_reserve_binding_capacity_even_after_recovery(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(audit.BUDGET, denial=2, binding=1):
            path = Path(directory) / "feed.json"
            journal = audit.Journal(path)
            binding = audit.select(str(NOW), EVENT, NOW)
            denials = [binding | {"code": "403", "auditID": f"00000000-0000-4000-8000-{i:012d}"}
                       for i in range(3)]
            with self.assertRaises(audit.CapacityError):
                journal.commit(denials, NOW)
            journal = audit.Journal(path)
            with self.assertRaises(audit.CapacityError):
                journal.commit(denials, NOW)
            self.assertEqual(journal.commit([binding], NOW), 1)
            self.assertEqual([json.loads(line) for line in path.read_bytes().splitlines()],
                             denials[:2] + [binding])
            self.assertEqual(audit.Journal(path).commit([binding] + denials[:2], NOW), 0)
            self.assertEqual(journal.commit([denials[2] | {"auditTimeNs": str(NOW + 361 * audit.SECOND)}],
                                            NOW + 361 * audit.SECOND), 1)

    def test_independent_queries_and_degraded_readiness(self):
        self.assertEqual(sum(n for _, n in audit.QUERIES.values()), audit.LIMIT)
        self.assertEqual(sum(audit.BUDGET.values()), 2500)
        self.assertIn("clusterrolebindings", audit.QUERIES["binding"][0])
        self.assertNotIn("40[13]", audit.QUERIES["binding"][0])
        for failures in ([None, ValueError("denial overflow")], [OSError(), None]):
            with patch.object(audit, "deliver", side_effect=failures) as send:
                with self.assertRaises((OSError, ValueError)):
                    audit.poll()
                self.assertEqual([c.args[0] for c in send.call_args_list], ["binding", "denial"])

    def test_failed_poll_preserves_last_success(self):
        with patch.object(audit, "poll", side_effect=[None, ValueError("overflow")]), \
                patch.object(audit, "Path") as marker, \
                patch.object(audit.time, "sleep", side_effect=[None, StopIteration]):
            with self.assertRaises(StopIteration):
                audit.run_reader()
            marker.assert_called_once_with("/health/delivered")
            marker.return_value.touch.assert_called_once_with()

    def test_rendered_boundaries(self):
        docs = yaml.safe_load_all(subprocess.check_output(["kustomize", "build", APP]))
        data = {(o["kind"], o["metadata"]["name"]): o["spec"] for o in docs if "spec" in o}
        pod = data["StatefulSet", "wazuh-core"]["template"]["spec"]
        reader = data["Deployment", audit.READER]["template"]["spec"]
        self.assertFalse(reader["automountServiceAccountToken"])
        self.assertFalse(any("hostPath" in v or "persistentVolumeClaim" in v for v in reader["volumes"]))
        receiver, = [c for c in pod["containers"] if c["name"] == "audit-receiver"]
        for c in (reader["containers"][0], receiver):
            self.assertEqual(c["securityContext"]["capabilities"]["drop"], ["ALL"])
            self.assertTrue(c["securityContext"]["runAsNonRoot"])
            self.assertTrue(c["securityContext"]["readOnlyRootFilesystem"])
            self.assertNotIn("envFrom", c)
            self.assertNotIn("env", c)
        self.assertEqual([m["subPath"] for m in receiver["volumeMounts"] if m["name"] == "state"],
                         ["audit-feed"])
        policy = data["NetworkPolicy", "wazuh-audit-receive"]
        self.assertEqual(policy["policyTypes"], ["Ingress"])
        self.assertEqual(policy["ingress"], [{"from": [{"podSelector": {
            "matchLabels": data["Deployment", audit.READER]["template"]["metadata"]["labels"]}}],
            "ports": [{"port": 8443, "protocol": "TCP"}]}])
        self.assertEqual(data["Certificate", audit.READER]["commonName"], audit.READER)
        self.assertEqual(data["Certificate", "wazuh-audit-server"]["dnsNames"], [audit.DESTINATION])
        self.assertEqual(data["Service", "wazuh-audit"]["selector"], policy["podSelector"]["matchLabels"])


class JournalMetrics(unittest.TestCase):
    def test_durable_progress_survives_quiet_polls_and_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "feed.json"
            target = Path(directory) / "journal.prom"
            journal = audit.Journal(path)
            row = audit.select(str(NOW), EVENT, NOW)
            self.assertEqual(journal.commit([row], NOW), 1)
            journal.commit([], NOW + 400 * audit.SECOND)
            journal = audit.Journal(path)
            journal.commit([], NOW + 500 * audit.SECOND)
            with patch.object(audit.time, "time", return_value=NOW // audit.SECOND + 500):
                journal.publish(target)
            self.assertEqual(target.read_text(), (
                'wazuh_audit_journal_timestamp_seconds{signal="100101"} 0\n'
                'wazuh_audit_journal_timestamp_seconds{signal="100102"} 1797206400\n'
                'wazuh_audit_journal_success_timestamp_seconds 1797206900\n'
            ))
            failed = row | {"code": "403", "auditTimeNs": str(NOW + 501 * audit.SECOND),
                            "auditID": "00000000-0000-4000-8000-000000000456"}
            with patch.object(audit.os, "fsync", side_effect=OSError), self.assertRaises(OSError):
                journal.commit([failed], NOW + 501 * audit.SECOND)
            self.assertEqual(journal.latest["denial"], 0)
            journal.commit([], NOW + 502 * audit.SECOND)
            self.assertEqual(journal.latest["denial"], 1797206901)
            before = target.read_bytes()
            with patch.object(Path, "replace", side_effect=OSError):
                journal.publish(target)
            self.assertEqual(target.read_bytes(), before)
