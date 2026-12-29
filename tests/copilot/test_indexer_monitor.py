"""Offline checks for the dormant monitoring overlays. No credentials or cluster."""
from copy import deepcopy
from pathlib import Path
import re
import subprocess
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[2]
SIEM = ROOT / "kubernetes/apps/siem"
MONITOR = SIEM / "indexer-monitor"
LABEL = "homelab0.org/indexer-monitor"
SERVICE = "wazuh-indexer-monitor.siem.svc.cluster.local"


def build(path):
    docs = list(yaml.safe_load_all(subprocess.check_output(["kustomize", "build", path])))
    objects = {(d["kind"], d["metadata"].get("namespace"), d["metadata"]["name"]): d for d in docs}
    assert len(objects) == len(docs)
    return objects


class IndexerMonitor(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = build(MONITOR / "client")
        cls.gateway = build(MONITOR / "gateway")

    def test_inactive(self):
        parent = build(SIEM)
        for item in parent.values():
            if item["kind"] == "Kustomization":
                self.assertNotIn("/indexer-monitor/", item["spec"]["path"])
        for name, path in (("wazuh", "wazuh/app"), ("soc-copilot-pilot", "copilot/entra")):
            self.assertEqual(parent["Kustomization", "flux-system", name]["spec"]["path"],
                             "./kubernetes/apps/siem/" + path)
        for stage in ("pki", "prepare"):
            obj = yaml.safe_load((MONITOR / (stage + "-ks.yaml")).read_text())
            self.assertEqual(obj["spec"]["path"], "./kubernetes/apps/siem/indexer-monitor/" + stage)
            self.assertNotIn(("Kustomization", "flux-system", obj["metadata"]["name"]), parent)

    def test_retains_workload_and_storage(self):
        for path, overlay, ns, name, role, extra in (
            ("wazuh/app", self.gateway, "siem", "wazuh-core", "gateway", ["ConfigMap", "NetworkPolicy", "Service"]),
            ("copilot/entra", self.client, "soc-pilot", "copilot", "client", ["CiliumNetworkPolicy", "ConfigMap"]),
        ):
            base = build(SIEM / path)
            self.assertEqual(sorted(k[0] for k in overlay.keys() - base.keys()), extra)
            projected = {key: deepcopy(overlay[key]) for key in base}
            for key, doc in base.items():
                if key[0] == "Password":
                    doc["spec"].setdefault("noUpper", False)
            template = projected["StatefulSet", ns, name]["spec"]["template"]
            self.assertEqual(template["metadata"]["labels"].pop(LABEL), role)
            first = base["StatefulSet", ns, name]["spec"]["template"]["spec"]["containers"][0]["name"]
            self.assertEqual(template["metadata"].pop("annotations"), {"kubectl.kubernetes.io/default-container": first})
            spec = template["spec"]
            sidecar, = [c for c in spec["containers"] if c["name"] == "indexer-monitor"]
            spec["containers"].remove(sidecar)
            spec["volumes"] = [v for v in spec["volumes"] if not v["name"].startswith("indexer-monitor-")]
            self.assertEqual(base, projected)
            self.assertRegex(sidecar["image"], r"^docker.io/nginxinc/nginx-unprivileged:[^@]+@sha256:[a-f0-9]{64}$")
            self.assertEqual(sidecar["securityContext"]["capabilities"]["drop"], ["ALL"])
            self.assertTrue(sidecar["securityContext"]["readOnlyRootFilesystem"])
            mounts = {m["mountPath"] for m in sidecar["volumeMounts"]}
            extra_paths = {"/reader", "/indexer-ca"} if role == "gateway" else set()
            self.assertEqual(mounts, {"/config", "/tmp", "/identity", "/peer"} | extra_paths)

    def test_only_monitor_port_between_peers(self):
        svc = self.gateway["Service", "siem", "wazuh-indexer-monitor"]["spec"]
        self.assertEqual(svc["type"], "ClusterIP")
        self.assertEqual(svc["selector"], {"app.kubernetes.io/name": "wazuh-core", LABEL: "gateway"})
        self.assertEqual(svc["ports"], [{"name": "https", "port": 19443, "targetPort": 19443, "protocol": "TCP"}])
        ingress = self.gateway["NetworkPolicy", "siem", "indexer-monitor"]["spec"]
        self.assertEqual(ingress["podSelector"]["matchLabels"], svc["selector"])
        rule, = ingress["ingress"]
        peer, = rule["from"]
        self.assertEqual(rule["ports"], [{"protocol": "TCP", "port": 19443}])
        self.assertEqual(peer["namespaceSelector"]["matchLabels"], {"kubernetes.io/metadata.name": "soc-pilot"})
        self.assertEqual(peer["podSelector"]["matchLabels"], {"app.kubernetes.io/name": "copilot-pilot", LABEL: "client"})
        outbound = self.client["CiliumNetworkPolicy", "soc-pilot", "indexer-monitor"]["spec"]
        self.assertEqual(outbound["endpointSelector"], peer["podSelector"])
        dns, server = outbound["egress"]
        self.assertEqual(dns["toPorts"][0]["rules"]["dns"], [{"matchName": SERVICE}])
        self.assertEqual(server, {
            "toEndpoints": [{"matchLabels": {"io.kubernetes.pod.namespace": "siem", **svc["selector"]}}],
            "toPorts": [{"ports": [{"port": "19443", "protocol": "TCP"}]}],
        })

    def test_cross_namespace_trust(self):
        pki = build(MONITOR / "pki")
        secrets = build(MONITOR / "prepare")
        for ns, usage, remote in (("siem", "server auth", "client-ca"), ("soc-pilot", "client auth", "gateway-ca")):
            leaf = pki["Certificate", ns, "indexer-monitor-leaf"]["spec"]
            self.assertEqual(leaf["usages"], ["digital signature", usage])
            self.assertEqual(leaf["issuerRef"], {"name": "indexer-monitor-ca"})
            if ns == "siem":
                self.assertEqual(leaf["dnsNames"], [SERVICE])
            else:
                self.assertEqual(leaf["commonName"], "copilot-indexer-monitor")
            peer = secrets["ExternalSecret", ns, "indexer-monitor-peer"]["spec"]["data"]
            self.assertEqual(peer, [{"secretKey": "ca.crt", "remoteRef": {
                "key": "copilot-indexer-monitor-trust", "property": remote}}])
        self.assertEqual(len(secrets), 3)
        files = secrets["ExternalSecret", "siem", "indexer-monitor-reader"]["spec"]["target"]["template"]["data"]
        self.assertIn("eq .reader .client", files["auth.conf"])
        self.assertIn("regexMatch", files["scope.conf"])

    def test_read_surface(self):
        client = (MONITOR / "client/nginx.conf").read_text()
        server = (MONITOR / "gateway/nginx.conf").read_text()
        self.assertIn("listen 127.0.0.1:19200;", client)
        self.assertIn("proxy_pass https://" + SERVICE + ":19443;", client)
        for conf in (client, server):
            self.assertIn("proxy_ssl_verify on;", conf)
            self.assertIn("access_log off;", conf)
        for control in ("ssl_verify_client on;", "CN=copilot-indexer-monitor", "proxy_pass_request_headers off;",
                        "proxy_pass_request_body off;", "if ($request_method != GET)", "location / { return 403; }"):
            self.assertIn(control, server)
        self.assertEqual(re.findall(r'if \(\$request_uri != "([^"]+)"', server),
                         ["/_cluster/health", "/_cat/allocation?format=json", "/_cat/indices?format=json"])
        self.assertEqual(server.count("proxy_pass "), 3)
        self.assertIn("/_cat/indices/$approved_index?format=json&h=index,docs.count,store.size,rep,health;", server)
        self.assertNotIn("proxy_ssl_verify off", server)
