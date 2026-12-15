"""Render the pilot and run synthetic events in its pinned, networkless manager."""
import json
import re
import subprocess
import unittest
from pathlib import Path
from xml.etree import ElementTree

import yaml

APP = Path(__file__).resolve().parents[2] / "kubernetes/apps/siem/wazuh/app"


class Pilot(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        objects = yaml.safe_load_all(subprocess.check_output(["kustomize", "build", APP]))
        cls.resources = {}
        cls.rendered = {}
        cls.secrets = {}
        for obj in objects:
            name = obj["metadata"]["name"]
            cls.rendered[obj["kind"], name] = obj
            if obj["kind"] == "ExternalSecret":
                cls.secrets[obj["metadata"]["name"]] = obj["spec"]
            elif obj["kind"] == "ConfigMap":
                if name.startswith("wazuh-config-"):
                    cls.resources[obj["kind"]] = obj
            elif obj["kind"] not in ("NetworkPolicy", "Service") or name in ("wazuh", "wazuh-isolation"):
                cls.resources[obj["kind"]] = obj
        cls.pod = cls.resources["StatefulSet"]["spec"]["template"]["spec"]

    def test_central_release(self):
        versions = {}
        for name in ("manager", "indexer", "dashboard"):
            image, = [c["image"] for c in self.pod["containers"] if c["name"] == name]
            match = re.fullmatch(
                rf"docker[.]io/wazuh/wazuh-{name}:(\d+\.\d+\.\d+)@sha256:[0-9a-f]{{64}}", image)
            self.assertIsNotNone(match, f"Expected a pinned Wazuh {name} release")
            versions[name] = match[1]
        self.assertEqual(len(set(versions.values())), 1, versions)

    def test_reinstall_preserves_accounts(self):
        spec = self.secrets["wazuh-core-bootstrap"]
        self.assertEqual(spec["refreshPolicy"], "CreatedOnce")
        self.assertEqual(spec["target"]["creationPolicy"], "Orphan")
        self.assertTrue(spec["target"]["immutable"])
        policy = self.resources["StatefulSet"]["spec"]["persistentVolumeClaimRetentionPolicy"]
        self.assertEqual(policy, {"whenDeleted": "Retain", "whenScaled": "Retain"})

    def test_vault_only_manages_the_human_password(self):
        spec = self.secrets["wazuh-admin"]
        self.assertEqual(spec["target"]["name"], "wazuh-admin")
        self.assertEqual(spec["refreshPolicy"], "Periodic")
        self.assertEqual(spec["secretStoreRef"], {"kind": "ClusterSecretStore", "name": "onepassword-connect"})
        self.assertNotIn("dataFrom", spec)
        self.assertEqual(spec["data"], [{"secretKey": "password", "remoteRef": {
            "key": "wazuh-core-bootstrap", "property": "password"}}])

    def test_isolation(self):
        policy = self.resources["NetworkPolicy"]["spec"]
        self.assertEqual(policy["podSelector"], {})
        self.assertCountEqual(policy["policyTypes"], ["Ingress", "Egress"])
        self.assertEqual((policy["ingress"], policy["egress"]), ([], []))
        self.assertFalse(self.pod["automountServiceAccountToken"])
        self.assertFalse(self.pod.get("hostNetwork"))
        init, = self.pod["initContainers"]
        self.assertEqual(init["name"], "security-sync")
        self.assertTrue(init["securityContext"]["runAsNonRoot"])
        self.assertEqual(init["securityContext"]["capabilities"]["drop"], ["ALL"])
        self.assertFalse(any("hostPath" in v for v in self.pod["volumes"]))
        for c in self.pod["containers"] + [init]:
            self.assertRegex(c["image"], r"@sha256:[0-9a-f]{64}$")
            self.assertFalse(c["securityContext"]["allowPrivilegeEscalation"])
            self.assertFalse(c["securityContext"].get("privileged"))
            for env in c.get("env", []):
                if "PASSWORD" in env["name"]:
                    self.assertNotEqual(env["valueFrom"]["secretKeyRef"]["key"], "admin")

    def test_replacement_does_not_reuse_retired_state(self):
        workload = self.resources["StatefulSet"]
        self.assertEqual(workload["metadata"]["name"], "wazuh-core")
        self.assertEqual(self.resources["Service"]["spec"]["selector"],
                         workload["spec"]["selector"]["matchLabels"])
        self.assertFalse(any("persistentVolumeClaim" in v for v in self.pod["volumes"]))
        names = {v["secret"]["secretName"] for v in self.pod["volumes"] if "secret" in v}
        self.assertEqual(names, {"wazuh-core-indexer", "wazuh-core-manager",
                                 "wazuh-core-dashboard", "wazuh-core-bootstrap", "wazuh-idp",
                                 "wazuh-admin", "wazuh-core-sync", "wazuh-audit-server",
                                 "wazuh-counts", "wazuh-counts-server"})
        self.assertEqual(self.secrets["wazuh-core-bootstrap"]["target"]["name"],
                         "wazuh-core-bootstrap")
        for c in self.pod["containers"]:
            for env in c.get("env", []):
                if "valueFrom" in env:
                    self.assertEqual(env["valueFrom"]["secretKeyRef"]["name"], "wazuh-core-bootstrap")

    def test_sync_identity_is_offline_only(self):
        init, = self.pod["initContainers"]
        indexer = next(c for c in self.pod["containers"] if c["name"] == "indexer")
        self.assertEqual(init["image"], indexer["image"])
        self.assertEqual(init["command"], ["/bin/bash", "/run/config/sync.sh"])
        secrets = {v["name"]: v["secret"]["secretName"] for v in self.pod["volumes"] if "secret" in v}
        isolated = {v for v, name in secrets.items() if name in ("wazuh-admin", "wazuh-core-sync")}
        self.assertEqual({m["name"] for m in init["volumeMounts"] if m.get("readOnly")} & isolated, isolated)
        for c in self.pod["containers"]:
            self.assertTrue(isolated.isdisjoint(m["name"] for m in c["volumeMounts"]))
        config = self.resources["ConfigMap"]["data"]
        self.assertNotIn("admin_dn", config["opensearch.yml"])
        self.assertIn('settings.put("plugins.security.authcz.admin_dn", List.of("CN=wazuh-sync"))',
                      config["SecuritySync.java"])
        self.assertNotIn(">> config/opensearch.yml", config["sync.sh"])
        self.assertNotIn("-nhnv", config["sync.sh"])
        self.assertIn('securityadmin -backup', config["sync.sh"])
        watched = self.resources["StatefulSet"]["metadata"]["annotations"]["secret.reloader.stakater.com/reload"]
        self.assertTrue({"wazuh-admin", "wazuh-idp"} <= set(watched.split(",")))
        self.assertNotIn("wazuh-core-sync", watched)

    def test_only_filebeat_receives_shipper_settings(self):
        manager = next(c for c in self.pod["containers"] if c["name"] == "manager")
        env = {e["name"]: e for e in manager["env"]}
        self.assertNotIn("INDEXER_PASSWORD", env)
        self.assertEqual(env["FILEBEAT_PASSWORD"]["valueFrom"]["secretKeyRef"]["key"], "shipper")
        self.assertEqual(env["INDEXER_URL"]["value"], "https://127.0.0.1:9200")
        self.assertEqual(env["FILEBEAT_SSL_VERIFICATION_MODE"]["value"], "full")
        config = self.resources["ConfigMap"]["data"]
        self.assertIn("${FILEBEAT_PASSWORD:?", config["prepare-input.sh"])
        indexer = ElementTree.fromstring(config["ossec.conf"]).find("indexer")
        self.assertEqual(indexer.findtext("enabled"), "no")
        self.assertEqual(indexer.findtext("hosts/host"), "https://127.0.0.1:1")

    def test_manager_recovery_does_not_depend_on_indexer(self):
        manager = next(c for c in self.pod["containers"] if c["name"] == "manager")
        live = manager["livenessProbe"]["exec"]
        self.assertEqual(live, manager["startupProbe"]["exec"])
        checks = live["command"][-1].strip().splitlines()
        self.assertTrue(all(line.startswith("pgrep ") for line in checks))
        for name in ("wazuh-analysisd", "wazuh-logcollector", "filebeat"):
            self.assertTrue(any(name in line for line in checks))
        self.assertIn("filebeat test output", manager["readinessProbe"]["exec"]["command"][-1])

    def test_rules(self):
        event = dict(actor="synthetic", auditID="00000000-0000-4000-8000-000000000001",
                     apiGroup="rbac.authorization.k8s.io", resource="clusterrolebindings",
                     subresource="", namespace="", stage="ResponseComplete", verb="patch", code="200")
        cases = [
            ({"code": "403"}, "100101"),
            ({"code": "401"}, "100101"),
            ({}, "100102"),
            ({"code": "201", "verb": "create"}, "100102"),
            ({"verb": "get"}, None),
            ({"apiGroup": "unrelated.example"}, None),
            ({"stage": "ResponseStarted"}, None),
            ({"code": "500"}, None),
        ]
        manager = next(c for c in self.pod["containers"] if c["name"] == "manager")
        cmd = ["podman", "run", "--rm", "-i", "--network=none", "--cap-drop=ALL",
               "--cap-add=" + ",".join(manager["securityContext"]["capabilities"]["add"]),
               "--security-opt=no-new-privileges", "--entrypoint=/bin/bash",
               "-v", f"{APP}/ossec.conf:/wazuh-config-mount/etc/ossec.conf:ro",
               "-v", f"{APP}/kubernetes_rules.xml:/wazuh-config-mount/etc/rules/kubernetes_rules.xml:ro",
               manager["image"].split(":", 1)[0] + "@" + manager["image"].split("@")[1],
               "-ec", "bash /etc/cont-init.d/0-wazuh-init >/dev/null 2>&1\n"
               "exec /var/ossec/bin/wazuh-logtest-legacy 2>&1"]
        stream = "".join(json.dumps(event | patch) + "\n" for patch, _ in cases)
        output = subprocess.check_output(cmd, input=stream, text=True, timeout=420)
        results = output.split("**Phase 1:")[1:]
        self.assertEqual(len(results), len(cases))
        for (_, expected), result in zip(cases, results):
            self.assertIn("**Phase 2:", result)
            alerts = re.findall(r"Rule id: '(10010[12])'", result)
            self.assertEqual(alerts, [expected] if expected else [], result)
            self.assertEqual("**Alert to be generated." in result, bool(expected), result)


if __name__ == "__main__":
    unittest.main()
