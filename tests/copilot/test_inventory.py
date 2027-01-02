"""Offline review contract. The overlays stay outside the live Flux graph."""
from pathlib import Path
import subprocess
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[2]
SIEM = ROOT / "kubernetes/apps/siem"
INV = SIEM / "inventory"
LABEL = "homelab0.org/inventory"


def build(path):
    docs = list(yaml.safe_load_all(subprocess.check_output(["kustomize", "build", path])))
    objects = {(d["kind"], d["metadata"].get("namespace"), d["metadata"]["name"]): d for d in docs}
    assert len(objects) == len(docs)
    return objects


def one(objects, kind, name):
    obj, = [d for (k, _, n), d in objects.items() if k == kind and n == name]
    return obj


class Inventory(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = build(INV / "client")
        cls.manager = build(INV / "manager")

    def test_dormant(self):
        parent = build(SIEM)
        for item in parent.values():
            if item["kind"] == "Namespace":
                continue
            self.assertNotIn("/inventory/", item["spec"]["path"])
        for name, path in (("wazuh", "wazuh/app"), ("soc-copilot-pilot", "copilot/entra")):
            self.assertEqual(one(parent, "Kustomization", name)["spec"]["path"],
                             "./kubernetes/apps/siem/" + path)

    def test_additive_only(self):
        reference = yaml.safe_load((SIEM / "copilot/access/deployment.yaml").read_text())
        image = reference["spec"]["template"]["spec"]["containers"][0]["image"]
        for role, overlay, path, ns, name, expected in (
            ("manager", self.manager, "wazuh/app", "siem", "wazuh-core",
             ["ConfigMap", "NetworkPolicy", "Service"]),
            ("client", self.client, "copilot/entra", "soc-pilot", "copilot",
             ["CiliumNetworkPolicy", "ConfigMap"]),
        ):
            base = build(SIEM / path)
            self.assertEqual(sorted(k[0] for k in overlay.keys() - base.keys()), expected)
            self.assertEqual([k for k in base if overlay[k] != base[k]], [("StatefulSet", ns, name)])
            original = one(base, "StatefulSet", name)["spec"]
            proposed = one(overlay, "StatefulSet", name)["spec"]
            self.assertEqual({k: v for k, v in proposed.items() if k != "template"},
                             {k: v for k, v in original.items() if k != "template"})
            template = proposed["template"]
            self.assertEqual(template["metadata"]["labels"][LABEL], role)
            before, after = original["template"]["spec"], template["spec"]
            self.assertEqual({k: v for k, v in before.items() if k not in ("containers", "volumes")},
                             {k: v for k, v in after.items() if k not in ("containers", "volumes")})
            self.assertEqual([c for c in after["containers"] if c["name"] != "inventory"], before["containers"])
            self.assertEqual([v for v in after["volumes"] if not v["name"].startswith("inventory-")],
                             before["volumes"])
            proxy, = [c for c in after["containers"] if c["name"] == "inventory"]
            self.assertEqual(proxy["image"], image)
            self.assertIn("@sha256:", image)
            self.assertEqual(proxy["securityContext"]["capabilities"]["drop"], ["ALL"])
            self.assertTrue(proxy["securityContext"]["readOnlyRootFilesystem"])
            mounts = {v["name"] for v in proxy["volumeMounts"]}
            shared = {"inventory-config", "inventory-tmp", "inventory-leaf", "inventory-peer"}
            self.assertEqual(mounts, shared | ({"inventory-reader", "ca"} if role == "manager" else set()))
            config, = [v for v in after["volumes"] if v["name"] == "inventory-config"]
            data = one(overlay, "ConfigMap", config["configMap"]["name"])["data"]
            self.assertEqual(data["nginx.conf"], (INV / role / "nginx.conf").read_text())

    def test_only_one_private_port(self):
        svc = one(self.manager, "Service", "wazuh-inventory")["spec"]
        self.assertEqual(svc["type"], "ClusterIP")
        self.assertEqual(svc["ports"], [{"name": "https", "protocol": "TCP", "port": 55443, "targetPort": 55443}])
        rule, = one(self.manager, "NetworkPolicy", "inventory")["spec"]["ingress"]
        self.assertEqual(rule["ports"], [{"protocol": "TCP", "port": 55443}])
        peer, = rule["from"]
        self.assertEqual(peer["namespaceSelector"]["matchLabels"], {"kubernetes.io/metadata.name": "soc-pilot"})
        self.assertEqual(peer["podSelector"]["matchLabels"],
                         {"app.kubernetes.io/name": "copilot-pilot", LABEL: "client"})
        dns, outbound = one(self.client, "CiliumNetworkPolicy", "inventory")["spec"]["egress"]
        self.assertEqual(dns["toPorts"][0]["rules"]["dns"],
                         [{"matchName": "wazuh-inventory.siem.svc.cluster.local"}])
        self.assertEqual(outbound, {
            "toEndpoints": [{"matchLabels": {"io.kubernetes.pod.namespace": "siem",
                                             "app.kubernetes.io/name": "wazuh-core", LABEL: "manager"}}],
            "toPorts": [{"ports": [{"port": "55443", "protocol": "TCP"}]}],
        })

    def test_identity_and_reader_boundaries(self):
        pki = build(INV / "pki")
        prep = build(INV / "prepare")
        for ns, usage in (("soc-pilot", "client auth"), ("siem", "server auth")):
            leaf = pki["Certificate", ns, "inventory-leaf"]["spec"]
            self.assertEqual(leaf["usages"], ["digital signature", usage])
            self.assertEqual(leaf["issuerRef"], {"name": "inventory-ca"})
            trust = prep["ExternalSecret", ns, "inventory-peer"]["spec"]
            self.assertEqual(trust["data"][0]["remoteRef"]["property"],
                             "manager-ca" if ns == "soc-pilot" else "client-ca")
        self.assertNotIn(("ExternalSecret", "soc-pilot", "inventory-reader"), prep)
        reader = prep["ExternalSecret", "siem", "inventory-reader"]["spec"]["target"]["template"]["data"]
        self.assertIn("b64enc", reader["auth.conf"])
        self.assertIn("regexMatch", reader["scope.conf"])
        # Each check ends in a name that no value has, which stops the template.
        names = {entry["secretKey"] for entry in prep["ExternalSecret", "siem", "inventory-reader"]["spec"]["data"]}
        for conf, stop in (("auth.conf", "invalid_inventory_credentials"),
                           ("scope.conf", "expected_one_numeric_agent_id_not_the_manager")):
            self.assertRegex(reader[conf], r"\A\{\{ if [^\n]+ \}\}\{\{ \." + stop + r" \}\}\{\{ end \}\}")
            self.assertNotIn(stop, names)

    def test_proxy_contract(self):
        client, server = ((INV / s / "nginx.conf").read_text() for s in ("client", "manager"))
        for config in (client, server):
            self.assertIn("proxy_ssl_verify on;", config)
            self.assertIn("access_log off;", config)
            self.assertNotIn("9200", config)
        self.assertIn("listen 127.0.0.1:55001;", client)
        for rule in ("ssl_verify_client on;", "if ($request_method != GET)", "include /reader/auth.conf;",
                     'if ($request_uri != "/agents?limit=500")', "include /reader/scope.conf;",
                     "agents_list=$inventory_agent&limit=1&select=", "location / { return 403; }"):
            self.assertIn(rule, server)
        self.assertEqual(server.count("proxy_pass "), 2)
