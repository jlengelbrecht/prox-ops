"""Run the control-plane collector against synthetic audit JSONL and a loopback Loki."""
import contextlib
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import tempfile
import time
import unittest
import urllib.request

import yaml

from test_alloy_native import ALLOY, CHART, HELM, RELEASE, Receiver, swap, uid

AUDIT = RELEASE.with_name("alloy-audit-helmrelease.yaml")
LOG = "/audit/kube-apiserver.log"
MARKER = "private-synthetic-marker"


def event(i, **changes):
    return dict({
        "kind": "Event", "apiVersion": "audit.k8s.io/v1", "level": "RequestResponse",
        "auditID": uid(i), "stage": "ResponseComplete", "verb": "create",
        "stageTimestamp": f"2026-12-14T00:00:{i:02}.123456Z",
        "user": {"username": MARKER, "groups": [MARKER]},
        "objectRef": {"apiGroup": "rbac.authorization.k8s.io", "resource": "rolebindings",
                      "namespace": "test", "name": MARKER},
        "responseStatus": {"code": 403, "message": MARKER},
        "requestObject": {"data": MARKER}, "responseObject": {"data": MARKER},
        "sourceIPs": [MARKER], "userAgent": MARKER, "annotations": {"reason": MARKER},
        "requestURI": "/api/v1/namespaces/test/pods/name/exec?command=" + MARKER,
    }, **changes)


def wait_for(condition, message):
    limit = time.monotonic() + 18
    while time.monotonic() < limit:
        if condition():
            return
        time.sleep(0.1)
    raise AssertionError(message)


class AuditTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        hr = yaml.safe_load(AUDIT.read_text())
        values = hr["spec"]["values"]
        cls.name = hr["metadata"]["name"]
        cls.tag = values["image"]["tag"]
        cls.version = hr["spec"]["chart"]["spec"]["version"]
        rendered = subprocess.check_output([HELM, "template", cls.name, str(CHART),
                                            "-n", "observability", "-f", "-"],
                                           input=json.dumps(values), text=True)
        cls.docs = {d["kind"]: d for d in yaml.safe_load_all(rendered) if d}
        cls.config = cls.docs["ConfigMap"]["data"]["config.alloy"]

    def test_isolated_control_plane_reader(self):
        self.assertEqual(set(self.docs), {"DaemonSet", "ConfigMap", "Service", "ServiceAccount", "ServiceMonitor"})
        self.assertFalse(self.docs["ServiceAccount"]["automountServiceAccountToken"])
        ds = self.docs["DaemonSet"]
        self.assertEqual(ds["metadata"]["labels"]["helm.sh/chart"], "alloy-" + self.version)
        self.assertIn("version " + self.tag + " ", subprocess.check_output([ALLOY, "--version"], text=True,
                                                                           stderr=subprocess.STDOUT))
        pod = ds["spec"]["template"]
        self.assertEqual(pod["metadata"]["labels"]["app.kubernetes.io/instance"], "alloy-audit")
        spec = pod["spec"]
        self.assertEqual(spec["serviceAccountName"], self.docs["ServiceAccount"]["metadata"]["name"])
        self.assertEqual(spec["nodeSelector"], {"node-role.kubernetes.io/control-plane": ""})
        self.assertEqual([v["hostPath"] for v in spec["volumes"] if "hostPath" in v],
                         [{"path": "/var/log/audit/kube", "type": "Directory"}])
        container, = spec["containers"]
        self.assertFalse(spec.get("initContainers"))
        self.assertIn({"name": "audit", "mountPath": "/audit", "readOnly": True}, container["volumeMounts"])
        sc = container["securityContext"]
        self.assertEqual((sc["runAsUser"], sc["runAsGroup"]), (65534, 65534))
        self.assertEqual(sc["capabilities"], {"drop": ["ALL"]})
        self.assertFalse(sc["allowPrivilegeEscalation"])
        self.assertTrue(sc["readOnlyRootFilesystem"])
        self.assertEqual(sc["seccompProfile"]["type"], "RuntimeDefault")
        host = next(e for e in container["env"] if e["name"] == "HOSTNAME")
        self.assertEqual(host["valueFrom"]["fieldRef"]["fieldPath"], "spec.nodeName")
        endpoint = self.docs["ServiceMonitor"]["spec"]["endpoints"][0]
        self.assertIn({"sourceLabels": ["__meta_kubernetes_pod_node_name"], "targetLabel": "node"},
                      endpoint["relabelings"])

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = self.root / "kube-apiserver.log"
        self.receiver = Receiver()
        self.addCleanup(self.receiver.server.server_close)
        self.addCleanup(self.receiver.server.shutdown)
        self.path = self.root / "config.alloy"
        replaced = swap(self.config, LOG, str(self.source), 1)
        self.path.write_text(swap(replaced, "http://loki:3100/loki/api/v1/push", self.receiver.url, 1))

    @contextlib.contextmanager
    def collector(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            address = "127.0.0.1:" + str(sock.getsockname()[1])
        with (self.root / "output").open("w+") as log:
            proc = subprocess.Popen([ALLOY, "run", "--disable-reporting", "--storage.path=" + str(self.root / "data"),
                                     "--server.http.listen-addr=" + address, str(self.path)],
                                    stdout=log, stderr=subprocess.STDOUT, env=dict(os.environ, HOSTNAME="ctrl-test"))

            def active():
                if proc.poll() is not None:
                    self.fail("Alloy exited before opening the fixture")
                try:
                    with urllib.request.urlopen("http://" + address + "/metrics", timeout=2) as response:
                        return any(line.startswith(b"loki_source_file_files_active_total{") and line.endswith(b" 1\n")
                                   for line in response)
                except OSError:
                    return False

            try:
                wait_for(active, "no active audit reader")
                yield
            finally:
                if proc.poll() is None:
                    proc.send_signal(signal.SIGTERM)
                proc.wait(timeout=20)
                log.seek(0)
                self.assertNotIn(MARKER, log.read())
        self.assertFalse(self.receiver.errors)

    def append(self, *rows):
        with self.source.open("a") as stream:
            for row in rows:
                print(row if isinstance(row, str) else json.dumps(row), file=stream)

    def received(self, number):
        wait_for(lambda: len(self.receiver.entries) >= number, "audit delivery timed out")

    def test_allowlist_and_timestamps(self):
        self.append(event(0))
        with self.collector():
            self.append(event(1), "{invalid" + MARKER, event(2, kind="Other"), event(3, stage="RequestReceived"),
                        event(4, auditID=MARKER), event(5, verb="get\n" + MARKER), event(6, stageTimestamp="bad"),
                        event(7, responseStatus=None), event(8, requestObject="X" * 270000),
                        event(9, objectRef={"namespace": 'x"' + MARKER}), {}, {"summary": MARKER},
                        event(10, stage="ResponseStarted", verb="watch", objectRef={}, responseStatus={"code": 200}))
            self.received(2)
        self.assertEqual(self.receiver.tenants, {"1"})
        self.assertEqual(len(self.receiver.entries), 2)
        for (labels, stamp, line), i in zip(self.receiver.entries, [1, 10]):
            self.assertEqual(labels, {"job": "kubernetes-audit", "node_name": "ctrl-test"})
            self.assertEqual(stamp, (1797206400 + i) * 10**9 + 123456000)
            self.assertNotIn(MARKER, line)
            data = json.loads(line)
            self.assertRegex(data.pop("actor"), "^[a-f0-9]{64}$")
            self.assertEqual(data, {"auditID": uid(i), "code": "403" if i == 1 else "200",
                                    "stage": "ResponseComplete" if i == 1 else "ResponseStarted",
                                    "apiGroup": "rbac.authorization.k8s.io" if i == 1 else "",
                                    "resource": "rolebindings" if i == 1 else "", "subresource": "",
                                    "namespace": "test" if i == 1 else "", "verb": "create" if i == 1 else "watch"})

    def test_rotation_and_restart(self):
        self.append(event(0))
        with self.collector():
            self.append(event(1))
            self.received(1)
            self.source.rename(self.root / "kube-apiserver.old")
            self.append(event(2))
            self.received(2)
        self.append(event(3))
        with self.collector():
            self.append(event(4))
            self.received(4)
        self.assertEqual([json.loads(line)["auditID"] for _, _, line in self.receiver.entries],
                         [uid(i) for i in range(1, 5)])
