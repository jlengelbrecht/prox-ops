"""Render the isolated Flux pilot and check its isolation without an API server."""
import importlib.util
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[2]
PILOT = ROOT / "kubernetes/apps/siem/copilot"
APP = PILOT / "app"


def render(path):
    return list(yaml.safe_load_all(subprocess.check_output(["kustomize", "build", path])))


class Pilot(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        resources = render(APP)
        cls.docs = {d["kind"]: d for d in resources}
        cls.sts = cls.docs["StatefulSet"]["spec"]
        cls.pod = cls.sts["template"]["spec"]
        cls.parts = {c["name"]: c for c in cls.pod["containers"]}
        cls.count = len(resources)

    def test_flux_activation(self):
        child = yaml.safe_load((PILOT / "ks.yaml").read_text())
        matches = [obj for obj in render(PILOT.parent)
                   if obj["kind"] == "Kustomization"
                   and obj["metadata"]["name"] == "soc-copilot-pilot"]
        self.assertEqual(matches, [child])
        self.assertEqual(child["metadata"]["namespace"], "flux-system")
        spec = child["spec"]
        self.assertFalse(spec.get("suspend", False))
        self.assertTrue(spec["wait"])
        self.assertEqual(ROOT / spec["path"], PILOT / "entra")
        self.assertEqual({(d.get("namespace", "flux-system"), d["name"])
                          for d in spec["dependsOn"]}, {
            ("flux-system", "external-secrets-operator"),
            ("kube-system", "cilium"),
            ("rook-ceph", "rook-ceph-cluster"),
            ("rook-ceph", "ceph-csi-drivers"),
        })

    def test_entra_overlay(self):
        # Only the Entra label, resolver options and egress policy differ from the base.
        active = render(PILOT / "entra")
        cnp, = [d for d in active if d["kind"] == "CiliumNetworkPolicy"]
        sts, = [d["spec"] for d in active if d["kind"] == "StatefulSet"]
        self.assertEqual(sts["updateStrategy"], {"type": "OnDelete"})
        template = sts["template"]
        self.assertEqual(template["spec"].pop("dnsConfig"),
                         {"options": [{"name": "ndots", "value": "1"}]})
        self.assertEqual(template["metadata"]["labels"].pop("homelab0.org/copilot-entra"), "enabled")
        self.assertCountEqual([d for d in active if d is not cnp], render(APP))
        self.assertEqual(cnp["metadata"]["namespace"], "soc-pilot")
        host = "login.microsoftonline.com"
        self.assertEqual(cnp["spec"], {
            "endpointSelector": {"matchLabels": {"app.kubernetes.io/name": "copilot-pilot",
                                                 "homelab0.org/copilot-entra": "enabled"}},
            "egress": [
                {"toEndpoints": [{"matchLabels": {"io.kubernetes.pod.namespace": "kube-system",
                                                  "k8s-app": "kube-dns"}}],
                 "toPorts": [{"ports": [{"port": "53", "protocol": p} for p in ("UDP", "TCP")],
                              "rules": {"dns": [{"matchName": host}]}}]},
                {"toFQDNs": [{"matchName": host}],
                 "toPorts": [{"ports": [{"port": "443", "protocol": "TCP"}]}]},
            ],
        })

    def test_commissioning_retired(self):
        self.assertNotIn("soc-copilot-admin", {d["metadata"]["name"] for d in render(PILOT.parent)})
        self.assertEqual(self.docs["ExternalSecret"]["spec"]["target"]["name"], "copilot-bootstrap")
        backend = self.parts["backend"]
        self.assertNotIn("COMMISSION_PILOT_ADMIN", {e["name"] for e in backend["env"]})
        for volume in self.pod["volumes"]:
            self.assertNotIn(volume["name"], {"commission", "admin-hash"})
        for mount in backend["volumeMounts"]:
            self.assertFalse(mount["mountPath"].startswith(("/run/commission", "/run/admin-hash")))

    def test_withdrawal_preserves_isolation(self):
        for kind in ("Namespace", "NetworkPolicy"):
            with self.subTest(kind=kind):
                annotations = self.docs[kind]["metadata"].get("annotations", {})
                self.assertEqual(annotations.get("kustomize.toolkit.fluxcd.io/prune"), "disabled")

    def test_isolation(self):
        self.assertEqual(self.count, 7)
        self.assertEqual(set(self.docs), {"ConfigMap", "NetworkPolicy", "Namespace", "Service",
                                         "StatefulSet", "ExternalSecret", "Password"})
        for kind, doc in self.docs.items():
            self.assertEqual(doc["metadata"]["name" if kind == "Namespace" else "namespace"],
                             "soc-pilot")
        self.assertEqual(self.docs["Namespace"]["metadata"]["labels"]
                         ["pod-security.kubernetes.io/enforce"], "restricted")
        policy = self.docs["NetworkPolicy"]["spec"]
        self.assertEqual(policy["podSelector"], {})
        self.assertEqual(set(policy["policyTypes"]), {"Ingress", "Egress"})
        self.assertEqual((policy["ingress"], policy["egress"]), ([], []))
        service = self.docs["Service"]["spec"]
        self.assertEqual(service["clusterIP"], "None")
        self.assertFalse(service.get("ports"))
        self.assertEqual(self.sts["replicas"], 1)
        self.assertFalse(self.pod["automountServiceAccountToken"])
        self.assertFalse(self.pod["enableServiceLinks"])
        for field in ("hostNetwork", "hostPID", "hostIPC", "initContainers"):
            self.assertFalse(self.pod.get(field))
        self.assertEqual(set(self.parts), {"frontend", "backend", "mysql", "store"})
        for c in self.parts.values():
            ctx = c["securityContext"]
            self.assertTrue(ctx["readOnlyRootFilesystem"])
            self.assertFalse(ctx["allowPrivilegeEscalation"])
            self.assertGreater(ctx["runAsUser"], 0)
            self.assertEqual(ctx["capabilities"], {"drop": ["ALL"]})
            self.assertRegex(c["image"], r"@sha256:[0-9a-f]{64}$")
            self.assertFalse(c.get("ports"))
            self.assertFalse(c.get("envFrom"))
            self.assertIn("exec", c["readinessProbe"])
        self.assertTrue(all(set(v) <= {"name", "configMap", "emptyDir"}
                            for v in self.pod["volumes"]))

    def test_local_bindings(self):
        nginx = self.docs["ConfigMap"]["data"]["nginx.conf"]
        self.assertEqual(re.findall(r"listen\s+(\S+)", nginx), ["127.0.0.1:8080", "8081"])
        self.assertIn("proxy_pass http://127.0.0.1:5000;", nginx)
        self.assertIn("connect-src 'self'", nginx)
        env = {e["name"]: e.get("value") for e in self.parts["backend"]["env"]}
        for key in ("SERVER_IP", "MYSQL_URL", "MINIO_URL"):
            self.assertEqual(env[key], "127.0.0.1")
        self.assertEqual(env["ENVIRONMENT"], "PILOT")
        self.assertEqual(env["MYSQL_ROOT_PASSWORD"], "unused")
        self.assertFalse(set(env) & {"TALON_URL", "TALON_API_KEY", "WAZUH_INDEXER_URL",
                                     "LITELLM_API_KEY", "OPENAI_API_KEY", "SMTP_HOST"})
        self.assertIn("--bind-address=127.0.0.1", self.parts["mysql"]["args"])
        self.assertIn("127.0.0.1:9000", self.parts["store"]["args"])

    def test_credential_lifecycle(self):
        self.assertEqual(self.sts["updateStrategy"]["type"], "OnDelete")
        self.assertEqual(self.sts["persistentVolumeClaimRetentionPolicy"],
                         {"whenDeleted": "Retain", "whenScaled": "Retain"})
        secret = self.docs["ExternalSecret"]["spec"]
        self.assertEqual(secret["refreshPolicy"], "CreatedOnce")
        target = secret["target"]
        self.assertTrue(target["immutable"])
        self.assertEqual(target["creationPolicy"], "Orphan")
        data = target["template"]["data"]
        ranges = [tuple(map(int, re.search(r"substr (\d+) (\d+)", v).groups()))
                  for v in data.values()]
        n = self.docs["Password"]["spec"]["length"]
        self.assertEqual(sorted(ranges), [(i, i+32) for i in range(0, n, 32)])
        root_users = set()
        for c in self.parts.values():
            for v in c.get("env", []):
                if "valueFrom" in v:
                    ref = v["valueFrom"]["secretKeyRef"]
                    self.assertIn(ref["key"], data)
                    self.assertEqual(ref["name"], target["name"])
                    if ref["key"] == "MYSQL_ROOT_PASSWORD":
                        root_users.add(c["name"])
        self.assertEqual(root_users, {"mysql"})
        volumes = {v["name"]: v for v in self.pod["volumes"]}
        self.assertEqual(volumes["first-login"]["emptyDir"]["medium"], "Memory")
        self.assertIn("bootstrap.py) 2>&1", self.parts["backend"]["args"][0])

    def test_bootstrap(self):
        spec = importlib.util.spec_from_file_location("private_boot", APP / "bootstrap.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        with tempfile.TemporaryDirectory() as d:
            dest = Path(d) / "admin"
            mod.capture(["unrelated", "Admin user password: plain=bad"], dest)
            self.assertFalse(dest.exists())
            first = "X" * 24
            mod.capture([f"Admin user password: length=24 plain={first!r}",
                         f"Admin user password: length=24 plain={'Y'*24!r}"], dest)
            self.assertEqual(dest.read_text().strip(), first)
