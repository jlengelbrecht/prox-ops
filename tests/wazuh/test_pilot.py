"""Render the pilot and run synthetic events in its pinned, networkless manager."""
import json
import re
import subprocess
import unittest
from pathlib import Path
from xml.etree import ElementTree

import yaml

APP = Path(__file__).resolve().parents[2] / "kubernetes/apps/siem/wazuh/app"


DEVICE_SENDERS = tuple(f"10.20.65.{host}" for host in
                       (5, 42, 47, 117, 156, 159, 167, 176, 186, 198, 212, 226))
AP_HOSTS = (5, 47, 159, 176, 186)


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

    def manager_command(self, command, *, loopback=False):
        manager = next(c for c in self.pod["containers"] if c["name"] == "manager")
        cmd = ["podman", "run", "--rm", "-i", "--network=none", "--cap-drop=ALL",
               "--cap-add=" + ",".join(manager["securityContext"]["capabilities"]["add"]),
               "--security-opt=no-new-privileges", "--entrypoint=/bin/bash"]
        for mount in manager["volumeMounts"]:
            if mount.get("subPath") in {"ossec.conf", "kubernetes_rules.xml",
                                        "unifi_rules.xml", "unifi_decoders.xml", "prepare-input.sh"}:
                self.assertTrue(mount["readOnly"])
                self.assertEqual(mount["name"], "config")
                filename = mount["subPath"]
                self.assertEqual(self.resources["ConfigMap"]["data"][filename], (APP / filename).read_text())
                cmd.extend(["-v", f"{APP}/{filename}:{mount['mountPath']}:ro"])
        image = manager["image"].split(":", 1)[0] + "@" + manager["image"].split("@")[1]
        setup = """bash /etc/cont-init.d/0-wazuh-init >/dev/null 2>&1
cd /var/ossec
"""
        if loopback:
            # Exercise the actual receiver and rules with isolated sender aliases.
            switch = next(ip for ip in DEVICE_SENDERS if int(ip.split(".")[-1]) not in AP_HOSTS)
            aliases = [("10.20.66.109", "127.0.0.4"), ("10.20.64.3", "127.0.0.3"),
                       ("10.20.66.1", "127.0.0.1"), (switch, "127.0.0.10")]
            aliases.extend((f"10.20.65.{host}", f"127.0.0.{i}") for i, host in enumerate(AP_HOSTS, 5))
            for src, alias in aliases:
                setup += f"sed -i 's@>{src.replace('.', '[.]')}<@>{alias}<@g' etc/ossec.conf\n"
                pattern = re.escape(src.replace(".", "[.]"))
                replacement = alias.replace(".", "[.]")
                setup += f"sed -i 's@{pattern}@{replacement}@g' unifi/rules/unifi_rules.xml\n"
        setup += """bin/wazuh-db
sleep 1
bin/wazuh-analysisd
for i in {1..30}; do test -S queue/sockets/logtest && break; sleep 0.5; done
test -S queue/sockets/logtest
"""
        return cmd + [image, "-ec", setup + command]

    def test_filebeat_replay(self):
        cmd = self.manager_command("""
mkdir -p /feed /run/manager-tls
touch /run/manager-tls/tls.{crt,key}
export FILEBEAT_PASSWORD=synthetic
bash /entrypoint-scripts/10-input.sh
bash /entrypoint-scripts/10-input.sh
filebeat test config
exec framework/python/bin/python3 -
""")
        subprocess.run(cmd, input=Path(__file__).with_name("filebeat_probe.py").read_text(),
                       text=True, timeout=120, check=True)

    def test_syslog_boundary(self):
        service = self.rendered["Service", "wazuh-syslog"]
        spec = service["spec"]
        self.assertEqual(service["metadata"]["annotations"]["external-dns.alpha.kubernetes.io/hostname"],
                         "syslog.homelab0.org")
        self.assertEqual(spec["type"], "LoadBalancer")
        self.assertEqual(spec["externalTrafficPolicy"], "Cluster")
        self.assertFalse(spec["allocateLoadBalancerNodePorts"])
        senders = ["10.20.66.1", "10.20.64.3", "10.20.66.109"]
        senders.extend(DEVICE_SENDERS)
        ranges = [f"{ip}/32" for ip in senders]
        self.assertEqual(spec["loadBalancerSourceRanges"], ranges)
        self.assertEqual(spec["ports"], [{"name": "syslog", "port": 514, "targetPort": 5514, "protocol": "UDP"}])
        self.assertEqual(spec["selector"], self.resources["StatefulSet"]["spec"]["selector"]["matchLabels"])
        policy = self.rendered["NetworkPolicy", "wazuh-syslog"]["spec"]
        self.assertEqual(policy["podSelector"], {"matchLabels": spec["selector"]})
        self.assertEqual(policy["ingress"], [{"from": [{"ipBlock": {"cidr": cidr}} for cidr in ranges],
                                              "ports": [{"protocol": "UDP", "port": 5514}]}])
        config = ElementTree.fromstring(self.resources["ConfigMap"]["data"]["ossec.conf"])
        self.assertEqual([[(x.tag, x.text) for x in r] for r in config.findall("remote")], [
            [("connection", "secure"), ("local_ip", "127.0.0.1"), ("port", "1514"), ("protocol", "tcp")],
            [("connection", "syslog"), ("port", "5514"), ("protocol", "udp")]
            + [("allowed-ips", ip) for ip in senders]])
        for setting in ("logall", "logall_json", "alerts_log"):
            self.assertEqual(config.findtext("global/" + setting), "no")

    def test_native_syslog(self):
        cmd = self.manager_command("bin/wazuh-remoted\nexec framework/python/bin/python3 -", loopback=True)
        subprocess.run(cmd, input=Path(__file__).with_name("syslog_probe.py").read_text(),
                       text=True, timeout=420, check=True)

    def test_ap_restart_boundaries(self):
        # Validate negative cases in a separate session before cooldown can hide a false positive.
        lines = [
            "procd: Process '/usr/sbin/hostapd -P test' exited with status 0 - scheduling for restart",
            "procd: Process '/usr/sbin/hostapd test' exited after 2 seconds with status 0. Scheduling for restart",
            "procd: Process '/usr/sbin/hostapd test' exited after 0 seconds with status 256. Stopped",
            "procd: Process '/usr/sbin/other -P test' exited with status 256 - scheduling for restart",
            "hostapd: driver initialization failed previously but recovered",
            "other: driver initialization failed.",
            "procd: Process '/usr/sbin/hostapd -P test' exited with status 256 - scheduling for restart",
        ]
        cmd = self.manager_command(f"exec bin/wazuh-logtest -l 10.20.65.{AP_HOSTS[0]} 2>&1")
        output = subprocess.check_output(cmd, input="\n".join(lines) + "\n", text=True, timeout=420)
        results = output.split("**Phase 1:")[1:]
        self.assertEqual(len(results), len(lines))
        self.assertFalse(any(re.search(r"id: '1002[23]", case) for case in results[:-1]))
        self.assertIn("id: '100221'", results[-1])

    def test_ap_prefix_and_stock_decoder(self):
        # A 12-character prefix and comma also match the stock Symantec prematch.
        header = "Dec 17 09:19:00 lab "
        prefix = header + "aa00bb11cc22,Example-AP-X2-6.8.2+1234: "
        lines = [
            header + "202612170919,1,2,3,synthetic,test,",
            prefix + "/usr/sbin/other[42]: atheros driver initialization failed.",
            prefix + "procd: Process '/usr/sbin/hostapd -s' exited with status 0 - scheduling for restart",
            prefix + "/usr/sbin/hostapd[42]: atheros driver initialization failed.",
            prefix + "procd: Process '/usr/sbin/hostapd -s' exited with status 256 - scheduling for restart",
        ]
        cmd = self.manager_command("exec bin/wazuh-logtest -l 10.20.65.159 2>&1")
        output = subprocess.check_output(cmd, input="\n".join(lines) + "\n", text=True, timeout=420)
        results = output.split("**Phase 1:")[1:]
        self.assertEqual(len(results), len(lines))
        self.assertIn("name: 'symantec-av'", results[0])
        self.assertFalse(any("unifi-ap-" in case for case in results[:3]))
        self.assertIn("id: '100233'", results[3])
        self.assertIn("id: '100223'", results[4])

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
        cmd = self.manager_command("exec bin/wazuh-logtest -l /feed/kubernetes-audit.json 2>&1")
        stream = "".join(json.dumps(event | patch) + "\n" for patch, _ in cases)
        output = subprocess.check_output(cmd, input=stream, text=True, timeout=420)
        results = output.split("**Phase 1:")[1:]
        self.assertEqual(len(results), len(cases))
        for (_, expected), result in zip(cases, results):
            self.assertIn("**Phase 2:", result)
            alerts = re.findall(r"(?m)^\s*id: '(10010[12])'", result)
            self.assertEqual(alerts, [expected] if expected else [], result)
            self.assertEqual("**Alert to be generated." in result, bool(expected), result)


if __name__ == "__main__":
    unittest.main()
