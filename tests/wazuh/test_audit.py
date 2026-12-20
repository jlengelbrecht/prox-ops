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
        self.assertEqual(sum(audit.QUERIES[k][1] for k in ("binding", "denial")), audit.LIMIT)
        self.assertTrue(all(0 < v[1] <= audit.LIMIT for v in audit.QUERIES.values()))
        self.assertEqual(sum(audit.BUDGET[k] for k in ("binding", "denial")), 2500)
        self.assertIn("clusterrolebindings", audit.QUERIES["binding"][0])
        self.assertNotIn("40[13]", audit.QUERIES["binding"][0])
        for failures in ([None, ValueError("denial overflow")], [OSError(), None]):
            with patch.object(audit, "deliver", side_effect=[*failures, None, None]) as send:
                with self.assertRaises((OSError, ValueError)):
                    audit.poll()
                self.assertEqual([c.args[0] for c in send.call_args_list], list(audit.QUERIES))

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


def record(i, signal="access", **overrides):
    values = {
        "access": ("", "pods", "exec", "get"),
        "pod": ("", "pods", "ephemeralcontainers", "patch"),
        "proxy": ("", "nodes", "proxy", "get"),
        "rbac": (audit.RBAC, "rolebindings", "", "patch"),
        "denial": ("", "pods", "exec", "get"),
        "sensitive": ("", "secrets", "", "get"),
        "gitops": ("kustomize.toolkit.fluxcd.io", "kustomizations", "", "patch"),
    }
    group, resource, sub, verb = values[signal]
    return EVENT | dict(auditID=f"00000000-0000-4000-8000-{i:012d}", actorClass="other",
                        namespace="" if signal == "proxy" else "media", apiGroup=group,
                        resource=resource, subresource=sub, verb=verb, signal=signal, podSecurity="none",
                        code="403" if signal == "denial" else "200",
                        auditTimeNs=str(NOW - (10 - i) * audit.SECOND)) | overrides


class Activity(unittest.TestCase):
    def test_validate(self):
        good = [record(1, signal) for signal in ("access", "pod", "rbac", "sensitive", "gitops", "proxy", "denial")]
        good.extend([record(1, stage="ResponseStarted", code="101"),
                     record(1, "proxy", stage="ResponseStarted", code="101"),
                     record(1, "rbac", actorClass="flux"), record(1, "rbac", resource="roles"),
                     record(1, "rbac", resource="clusterroles", namespace=""),
                     record(1, "pod", subresource="", podSecurity="privileged"),
                     record(1, "sensitive", actorClass="service", verb="list", namespace=""),
                     record(1, "sensitive", resource="serviceaccounts", subresource="token", verb="create")])
        bad = [record(1, stage="ResponseComplete", code="101"), record(1, stage="ResponseStarted", code="200"),
               record(1, "proxy", code="101"), record(1, "proxy", stage="ResponseStarted"),
               record(1, verb="create", podSecurity="privileged"),
               record(1, "rbac", verb="get"), record(1, "rbac", apiGroup="other"),
               record(1, "gitops", subresource="status"), record(1, "gitops", actorClass="flux"),
               record(1, "sensitive", actorClass="node"), record(1, "sensitive", actorClass="service"),
               record(1, "pod", subresource=""), record(1, actorClass="system:admin"),
               record(1, podSecurity="text"), record(1, requestObject={}), record(1, priorID="forged")]
        for item in good:
            values = item.copy()
            self.assertEqual(audit.select(values.pop("auditTimeNs"), values, NOW), item)
        for item in bad:
            values = item.copy()
            with self.assertRaises(ValueError, msg=str(values)):
                audit.select(values.pop("auditTimeNs"), values, NOW)
        with self.assertRaises(ValueError):
            json.loads('{"signal":"pod","signal":"access"}', object_pairs_hook=audit.unique)

    def test_controls_and_source_time(self):
        for role in ("flux", "service"):
            self.assertEqual(list(audit.reviews([record(1, "rbac", actorClass=role)], {})), [])
        first = record(1, "rbac", auditTimeNs=str(NOW - audit.PAIR_WINDOW))
        last = record(2, auditTimeNs=str(NOW))
        pair, = audit.reviews([last, first], {})
        self.assertEqual(pair["reviewKind"], "rbac_access")
        self.assertEqual(int(pair["auditTimeNs"]) - int(pair["priorTimeNs"]), 120_000_000_000)
        for tie in (0, 3):
            tied = record(tie, "rbac", auditTimeNs=str(NOW))
            self.assertEqual(list(audit.reviews([last, tied], {})), [])
            self.assertEqual(list(audit.reviews([last, tied, first], {})), [pair])
        for patch_ in (dict(actor="c" * 64), dict(namespace="other"), dict(actorClass="flux"),
                       dict(auditTimeNs=str(NOW + 1)), dict(auditTimeNs=first["auditTimeNs"])):
            self.assertEqual(list(audit.reviews([first, last | patch_], {})), [])
        for actor in ("anonymous", "delegated", "unknown", "node"):
            self.assertEqual(list(audit.reviews([first | dict(actorClass=actor), last | dict(actorClass=actor)], {})), [])
        self.assertEqual(list(audit.reviews([record(1, "denial", subresource="attach"), last], {})), [])

    def test_reverse_arrival_recovery_and_ambiguous_runtime(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "audit.json"
            rows = [record(i, name) for i, name in enumerate(("gitops", "rbac", "denial", "access", "sensitive"))]
            with patch.object(audit, "runtime_times", return_value={}):
                journal = audit.Journal(path)
                self.assertEqual(journal.commit(rows[3:], NOW), 2)
                self.assertEqual(audit.Journal(path).commit(rows[:3], NOW), 3)
            with patch.object(audit, "runtime_times", return_value={"detect-cryptominers": NOW}):
                for _ in range(2):
                    self.assertEqual(audit.Journal(path).commit(rows[::-1], NOW), 0)
            lines = [json.loads(v) for v in path.read_text().splitlines()]
            matches = [v for v in lines if "reviewKind" in v]
            self.assertEqual(len(lines), 10)
            self.assertCountEqual([v["reviewKind"] for v in matches],
                                  ["gitops_rbac", "rbac_access", "access_sensitive", "runtime", "denied_access"])
            runtime, = [v for v in matches if v["reviewKind"] == "runtime"]
            self.assertNotIn("actor", runtime)
            self.assertEqual(runtime["runtimeTimeNs"], str(NOW))
            self.assertEqual(list(audit.reviews([record(1, namespace="other")], {"detect-cryptominers": NOW})), [])
            with self.assertRaises(ValueError):
                audit.Journal(path).commit([runtime], NOW)

    def test_runtime_allowlist_and_injected_values(self):
        with tempfile.TemporaryDirectory() as root:
            source = Path(root) / "krt.prom"
            self.assertEqual(audit.runtime_times(source), {})
            source.write_text('wazuh_krt_journal_timestamp_seconds{signal="detect-cryptominers"} 1797206400\n'
                              'wazuh_krt_journal_timestamp_seconds{signal="krt-sentinel"} 1797206400\n'
                              'wazuh_krt_journal_timestamp_seconds{signal="fileflows-privilege-monitor"} 0\n')
            guards = ("media-xmrig", "sonarr-xmrig", "media-runtime-socket", "sonarr-runtime-socket")
            with source.open("a") as out:
                for policy in (*guards, "other-xmrig", "sonarr-socket"):
                    print(f'wazuh_krt_journal_timestamp_seconds{{signal="{policy}"}} 1797206400', file=out)
            self.assertEqual(audit.runtime_times(source), dict.fromkeys(("detect-cryptominers", *guards), NOW))


def context(i, signal, role, target, **extra):
    actor = next(key for key, name in audit.CONTROLLERS.items() if name == role)
    return record(i, signal, actor=actor, targetClass=target, dryRun="no") | extra


def retry_pair():
    start = NOW + 21630 * audit.SECOND
    common = dict(actorClass="service", namespace="media")
    return [context(1, "denial", "newsletter", "newsletter_exec", auditTimeNs=str(start), **common),
            context(2, "access", "newsletter", "newsletter_exec", auditTimeNs=str(start + 100_000_000),
                    stage="ResponseStarted", code="101", verb="create", **common)]


class Tuning(unittest.TestCase):
    def test_gate_scope(self):
        manifest = APP.parents[2] / "openbao/gate-reader/app/resourceset.yaml"
        inputs = yaml.safe_load(manifest.read_text())["spec"]["inputs"]
        self.assertEqual(audit.GATE_NAMESPACES, {row["namespace"] for row in inputs})

    def test_controller_bounds(self):
        gate = context(1, "rbac", "flux_operator", "gate_binding", actorClass="service", dryRun="yes")
        config = context(2, "sensitive", "talos", "backup", namespace="etcd-backup")
        watch = context(3, "sensitive", "apiserver", "cluster_watch", verb="watch", namespace="")
        token = context(4, "sensitive", "controller_manager", "controller_token", verb="create",
                        resource="serviceaccounts", subresource="token", namespace="kube-system", code="201")
        helm = context(5, "sensitive", "helm", "helm_storage", actorClass="delegated", verb="list",
                       namespace="flagger-pilot")
        for row, label in ((gate, "reconcile"), (config, "config"), (watch, "watch"), (token, "token"),
                           (helm, "storage")):
            self.assertEqual(audit.annotate(row).get("baseline"), label)
            for patch_ in (dict(actor="0"*64), dict(actorClass="anonymous"), dict(namespace="unexpected"),
                           dict(dryRun="unknown"), dict(targetClass="none"), dict(code="202"), dict(verb="delete")):
                self.assertNotIn("baseline", audit.annotate(row | patch_))
        for dry in ("no", "unknown"):
            self.assertNotIn("baseline", audit.annotate(gate | dict(dryRun=dry)))
        for patch_ in (dict(controller="flux_operator"), dict(baseline="reconcile"), dict(dryRun="true"),
                       dict(targetClass="raw"), dict(targetClass=[]), dict(requestURI="/")):
            bad = gate | patch_
            with self.assertRaises(ValueError):
                audit.select(bad.pop("auditTimeNs"), bad, NOW)

    def test_possible_retry_and_recovery(self):
        before, after = retry_pair()
        now = int(after["auditTimeNs"])
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "journal"
            self.assertEqual(audit.Journal(path).commit([after], now), 1)
            self.assertEqual(audit.Journal(path).commit([before], now), 1)
            self.assertEqual(audit.Journal(path).commit([before, after], now), 0)
            rows = [json.loads(line) for line in path.read_text().splitlines()]
            self.assertEqual([r.get("baseline") for r in rows], [None, None, "possible_retry"])
            self.assertEqual(rows[-1]["reviewKind"], "denied_access")
        for patch_ in (dict(verb="get"), dict(targetClass="none"), dict(dryRun="yes"),
                       dict(auditTimeNs=str(now + audit.SECOND)), dict(stage="ResponseComplete", code="200")):
            review, = audit.reviews(map(audit.annotate, [before, after | patch_]), {})
            self.assertNotIn("baseline", review)
        for key, value in (("actor", "b"*64), ("namespace", "elsewhere"), ("subresource", "attach")):
            review, = audit.reviews([audit.annotate(row | {key: value}) for row in (before, after)], {})
            self.assertNotIn("baseline", review)
        review, = audit.reviews([audit.annotate(row | dict(auditTimeNs=str(int(row["auditTimeNs"]) + 3600*audit.SECOND)))
                                 for row in (before, after)], {})
        self.assertNotIn("baseline", review)
