"""Run the control-plane collector against synthetic audit JSONL and a loopback Loki."""
import contextlib
import json
import os
import runpy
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
                         [{"path": "/var/log/audit/kube", "type": ""}])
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
            if i == 1:
                self.assertEqual(data.pop("actorClass"), "other")
                self.assertEqual(data.pop("signal"), "denial")
                self.assertEqual(data.pop("dryRun"), "no")
                self.assertEqual(data.pop("targetClass"), "none")
                self.assertEqual(data.pop("podSecurity"), "none")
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

    def test_review_signals_and_receiver_parity(self):
        receiver = runpy.run_path(str(AUDIT.parents[3] / "siem/wazuh/app/audit.py"))
        rows, expected = [], []
        violation = "pod-security.kubernetes.io/audit-violations"
        flux = "system:serviceaccount:flux-system:"
        kustomize = "kustomize.toolkit.fluxcd.io"
        helm = "helm.toolkit.fluxcd.io"

        def add(signal, resource, verb, sub="", *, group="", ns="test", actor=MARKER,
                role="other", code=200, phase="ResponseComplete", psa="none", **extras):
            rows.append(event(len(rows) + 1, verb=verb, stage=phase, user={"username": actor},
                              responseStatus={"code": code}, objectRef=dict(namespace=ns, resource=resource,
                              subresource=sub, apiGroup=group, name=MARKER), **extras))
            expected.append((signal, role, psa) if signal else (None,) * 3)

        add("gitops", "kustomizations", "patch", group=kustomize)
        add("rbac", "rolebindings", "create", group=receiver["RBAC"])
        add("denial", "pods", "get", "exec", code=403)
        add("access", "pods", "get", "exec", code=101, phase="ResponseStarted")
        add("sensitive", "secrets", "get")
        add(None, "pods", "get", "exec", code=101)
        add("access", "pods", "create", "attach", annotations={violation: "privileged=true"})
        add("access", "pods", "create", "portforward")
        add("proxy", "nodes", "get", "proxy", ns="", code=101, phase="ResponseStarted")
        add(None, "nodes", "get", "proxy", ns="", code=101)
        add("proxy", "nodes", "get", "proxy", ns="")
        add("pod", "pods", "patch", "ephemeralcontainers")
        add("pod", "pods", "create", annotations={violation: MARKER + " privileged=true)"}, psa="privileged")
        add("pod", "pods", "update", annotations={violation: MARKER + " unprivileged=true"}, psa="violation")
        add(None, "pods", "create", annotations={"other": "privileged=true"})
        add(None, "pods", "patch", "status", annotations={violation: MARKER})
        add("sensitive", "serviceaccounts", "create", "token")
        add("sensitive", "secrets", "list", ns="", actor=flux + "other", role="service")
        add(None, "secrets", "get", actor=flux + "other")
        add(None, "secrets", "get", actor="system:node:test")
        add("binding", "clusterrolebindings", "patch", group=receiver["RBAC"], ns="",
            actor=flux + "helm-controller", role="flux")
        add("rbac", "roles", "update", group=receiver["RBAC"], actor=flux + "kustomize-controller", role="flux")
        add(None, "kustomizations", "patch", group=kustomize, actor=flux + "kustomize-controller")
        add(None, "helmreleases", "update", group=helm, actor=flux + "helm-controller")
        add(None, "helmreleases", "patch", "status", group=helm)
        add("gitops", "helmreleases", "patch", group=helm, actor=flux + "helm-controller-copy", role="service")
        add("gitops", "helmreleases", "patch", group=helm, actor=flux + "helm-controller",
            role="delegated", impersonatedUser={"username": MARKER})
        add("access", "pods", "get", "exec", actor="", role="unknown")
        add("denial", "secrets", "get", actor="system:anonymous", role="anonymous", code=401)
        add("denial", "secrets", "get", actor="system:node:test", role="node", code=403)
        self.source.touch()
        with self.collector():
            self.append(*rows)
            self.received(len(rows))
        self.assertEqual(len(self.receiver.entries), len(rows))
        selected = []
        for i, (labels, stamp, line) in enumerate(self.receiver.entries, 1):
            self.assertEqual(labels, {"job": "kubernetes-audit", "node_name": "ctrl-test"})
            self.assertEqual(stamp, (1797206400 + i) * 10**9 + 123456000)
            self.assertNotIn(MARKER, line)
            self.assertNotIn(flux, line)
            data = json.loads(line)
            self.assertEqual(data["auditID"], uid(i))
            self.assertEqual((data.get("signal"), data.get("actorClass"), data.get("podSecurity")), expected[i-1], i)
            if "signal" in data:
                selected.append(receiver["select"](str(stamp), data, stamp))
            else:
                self.assertEqual(set(data), set(receiver["PATTERNS"]))
        self.assertNotEqual(selected[0]["actor"], selected[-1]["actor"])
        pairs = list(receiver["reviews"](reversed(selected[:5]), {}))
        self.assertEqual([pair["reviewKind"] for pair in pairs],
                         ["gitops_rbac", "rbac_access", "denied_access", "access_sensitive"])
        self.assertTrue(all(0 < int(p["auditTimeNs"]) - int(p["priorTimeNs"]) <= 2 * 10**9 for p in pairs))
        self.assertEqual(list(receiver["reviews"]([v for v in selected if v["actorClass"] == "flux"], {})), [])

    def test_minimized_controller_hints(self):
        receiver = runpy.run_path(str(AUDIT.parents[3] / "siem/wazuh/app/audit.py"))
        rows, expected = [], []
        operator = "system:serviceaccount:flux-system:flux-operator"
        controller = "system:kube-controller-manager"
        pilot = "system:serviceaccount:flagger-pilot:flux-flagger-pilot"
        helm = "system:serviceaccount:flux-system:helm-controller"
        newsletter = "system:serviceaccount:media:tautulli-newsletter-sync"

        def add(actor, ns, resource, name, verb, baseline=None, *, code=200, sub="", dry="no",
                uri="/api/test", delegate=None, client=MARKER, phase="ResponseComplete"):
            ref = {"resource": resource, "namespace": ns, "subresource": sub}
            if resource in ("roles", "rolebindings", "clusterroles"):
                ref["apiGroup"] = receiver["RBAC"]
            if name:
                ref["name"] = name
            row = event(len(rows)+1, objectRef=ref, user={"username": actor}, responseStatus={"code": code},
                        stage=phase, verb=verb, requestURI=uri, userAgent=client)
            if delegate:
                row["impersonatedUser"] = {"username": delegate}
            rows.append(row)
            expected.append((dry, baseline))

        for tail, dry in (("?dryRun=All", "yes"), ("?fieldManager=flux&dryRun=All&force=true", "yes"),
                          ("?dryRun=All&dryRun=All", "unknown"), ("?dryRun&dryRun=All", "unknown"),
                          ("?dryRun=All&dryRun=", "unknown"), ("?dry%52un=All", "unknown"),
                          ("?dryRun=all", "unknown"), ("&dryRun=All", "unknown"),
                          ("?dryRun=All%26force=true", "unknown"), ("?dryRun=All#frag", "unknown"),
                          ("?value=dryRun=All", "no"), ("?value=?dryRun=All", "unknown"), ("", "no")):
            add(operator, "media", "rolebindings", "gate-reader", "patch", "reconcile" if dry == "yes" else None,
                uri="/apis/test/gate-reader" + tail, dry=dry)
        for ns, res, obj, ok in (("flux-system", "roles", "gate-reader-kustomizations", True),
                                 ("", "clusterroles", "flux-edit-flux-system", True),
                                 ("", "clusterroles", "flux-edit-flux-system-extra", False),
                                 ("media", "rolebindings", "gate-reader-extra", False),
                                 ("access", "rolebindings", "gate-reader", False)):
            add(operator, ns, res, obj, "patch", "reconcile" if ok else None, uri="/apis/test?dryRun=All", dry="yes")
        add("talos:admin", "etcd-backup", "secrets", "etcd-backup", "get", "config")
        add("talos:admin", "system-upgrade", "secrets", "tuppr-talosconfig", "get", "config")
        add("talos:admin", "etcd-backup", "secrets", MARKER, "get")
        add("talos:admin", "system-upgrade", "secrets", "tuppr-talosconfig", "get", delegate=MARKER)
        add("talos:admin", "etcd-backup", "secrets", "etcd-backup", "get", uri="", dry="unknown")
        for who in ("talos:admin", "system:apiserver", controller):
            add(who, "", "secrets", None, "watch", "watch")
        add(controller, "kube-system", "secrets", None, "watch")
        add(controller, "kube-system", "serviceaccounts", "job-controller", "create", "token", code=201, sub="token")
        add(controller, "kube-system", "serviceaccounts", "fake-controller", "create", code=201, sub="token")
        add(controller, "other", "serviceaccounts", "job-controller", "create", code=201, sub="token")
        selector = "/api/test?labelSelector=name%3D" + MARKER + "%2Cowner%3Dhelm"
        add(helm, "flagger-pilot", "secrets", None, "list", "storage", delegate=pilot, uri=selector)
        add(helm, "flagger-pilot", "secrets", None, "list", delegate=MARKER, uri=selector)
        add(helm, "flagger-pilot", "secrets", None, "list", delegate=pilot, uri=selector + "-other")
        add(helm, "flagger-pilot", "secrets", None, "list", delegate=pilot, uri=selector + "&labelSelector=all")
        add(helm, "flagger-pilot", "secrets", None, "list", delegate=pilot,
            uri="/api/test?labelSelector&limit=1&labelSelector=owner%3Dhelm")
        add(helm, "flagger-pilot", "secrets", None, "list", delegate=pilot,
            uri="/api/test?labelSelector=owner%3Dhelm&limit=1&labelSelector")
        for verb, code in (("get", 403), ("create", 101)):
            add(newsletter, "media", "pods", "tautulli-bcdd6d859d-2kmcs", verb, code=code, sub="exec",
                client="kubectl/v1.37.4 " + MARKER, phase="ResponseStarted" if code == 101 else "ResponseComplete")
        add(newsletter, "media", "pods", "other-bcdd6d859d-2kmcs", "get", code=403, sub="exec", client="kubectl/v1.37")
        add(newsletter, "media", "pods", "tautulli-bcdd6d859d-2kmcs", "get", code=403, sub="exec")
        self.source.touch()
        with self.collector():
            self.append(*rows)
            self.received(len(rows))
        projected = []
        self.assertEqual(len(self.receiver.entries), len(rows))
        for i, (labels, stamp, line) in enumerate(self.receiver.entries):
            self.assertEqual(set(labels), {"job", "node_name"})
            for value in (MARKER, "gate-reader", "tuppr-talosconfig", "kubectl/",
                          "system:", "talos:", "job-controller", "tautulli-", "labelSelector", "/api"):
                self.assertNotIn(value, line)
            data = json.loads(line)
            item = receiver["annotate"](receiver["select"](str(stamp), data, stamp))
            self.assertEqual((data["dryRun"], item.get("baseline")), expected[i], i)
            projected.append(item)
        self.assertEqual([e["targetClass"] for e in projected[-2:]], ["none", "none"])
        projected = projected[:-2]
        # Replay the last two projected records in the scheduled UTC window.
        for item in projected[-2:]:
            item["auditTimeNs"] = str(int(item["auditTimeNs"]) + 21600 * 10**9)
        review, = receiver["reviews"](projected[-2:], {})
        self.assertEqual(review.get("baseline"), "possible_retry")
