"""Render the pilot and run synthetic events in its pinned, networkless manager."""
import datetime
import json
import re
import runpy
import tempfile
import time
import subprocess
import unittest
from pathlib import Path
from xml.etree import ElementTree

import yaml

APP = Path(__file__).resolve().parents[2] / "kubernetes/apps/siem/wazuh/app"


DEVICE_SENDERS = tuple(f"10.20.65.{host}" for host in
                       (5, 42, 47, 117, 156, 159, 167, 176, 186, 198, 212, 226))
AP_HOSTS = (5, 47, 159, 176, 186)
SWITCH_HOSTS = (156, 167, 198, 212, 226)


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
        self.assertEqual([v["persistentVolumeClaim"]["claimName"] for v in self.pod["volumes"]
                          if "persistentVolumeClaim" in v], ["wazuh-snapshots"])
        names = {v["secret"]["secretName"] for v in self.pod["volumes"] if "secret" in v}
        self.assertEqual(names, {"wazuh-core-indexer", "wazuh-core-manager",
                                 "wazuh-core-dashboard", "wazuh-core-bootstrap", "wazuh-idp",
                                 "wazuh-admin", "wazuh-core-sync", "wazuh-audit-server", "wazuh-krt-server", "wazuh-identity-server",
                                 "wazuh-counts", "wazuh-counts-server", "wazuh-notify-server", "wazuh-repeat", "wazuh-daily"})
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
            if mount.get("subPath") in {"ossec.conf", "kubernetes_rules.xml", "krt_rules.xml", "identity_rules.xml",
                                        "unifi_rules.xml", "unifi_decoders.xml", "prepare-input.sh", "custom-notify"}:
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
            aliases = [("10.20.66.109", "127.0.0.4"), ("10.20.64.3", "127.0.0.3"),
                       ("10.20.66.1", "127.0.0.1"),
                       ("10.20.65.42", "127.0.0.15"), ("10.20.65.117", "127.0.0.16")]
            aliases.extend((f"10.20.65.{host}", f"127.0.0.{i}") for i, host in enumerate(SWITCH_HOSTS, 10))
            aliases.extend((f"10.20.65.{host}", f"127.0.0.{i}") for i, host in enumerate(AP_HOSTS, 5))
            self.assertCountEqual([src for src, _ in aliases[3:]], DEVICE_SENDERS)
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

    def test_notification_boundary(self):
        config = self.resources["ConfigMap"]["data"]
        integration, = ElementTree.fromstring(config["ossec.conf"]).findall("integration")
        self.assertEqual(integration.findtext("rule_id"), "100211")
        exporter, = [c for c in self.pod["containers"] if c["name"] == "notify"]
        self.assertTrue(exporter["securityContext"]["runAsNonRoot"])
        self.assertEqual({m["mountPath"] for m in exporter["volumeMounts"]},
                         {"/run/notify-web.yaml", "/signals", "/repeat", "/daily", "/tls", "/journal", "/indexed", "/snapshot-signals", "/krt-signals", "/identity-signals"})
        self.assertTrue(all(m["readOnly"] for m in exporter["volumeMounts"]))
        tls = yaml.safe_load(config["notify-web.yaml"])["tls_server_config"]
        self.assertEqual(tls["client_auth_type"], "RequireAndVerifyClientCert")
        self.assertEqual(tls["client_allowed_sans"], ["wazuh-notify-client.siem.svc"])
        ingress, = self.rendered["NetworkPolicy", "wazuh-notify"]["spec"]["ingress"]
        self.assertEqual(ingress["ports"], [{"port": 9108, "protocol": "TCP"}])
        peer, = ingress["from"]
        self.assertEqual(peer["namespaceSelector"]["matchLabels"]["kubernetes.io/metadata.name"],
                         "observability")
        self.assertEqual(peer["podSelector"]["matchLabels"]["prometheus"], "kube-prometheus-stack-prometheus")

    def test_notification_routes(self):
        am = APP.parents[2] / "observability/kube-prometheus-stack/app/alertmanager-externalsecret.yaml"
        template = yaml.safe_load(am.read_text())["spec"]["target"]["template"]["data"]["alertmanager.yaml"]
        config = yaml.safe_load(template.replace("{{`", "").replace("`}}", ""))
        routes = config["route"]["routes"]
        names = [route["receiver"] for route in routes]
        for name in ("discord", "pushover"):
            receiver, = [r for r in config["receivers"] if r["name"] == name]
            item, = receiver[name + "_configs"]
            self.assertIn('eq .CommonLabels.alertname "WazuhWarpgateOpenBaoRecoveryMissed"', item["message"])
            self.assertIn("Window ended", item["title"])
            self.assertIn("Verify Warpgate access to OpenBao", item["message"])
            self.assertIn("Nothing to do.", item["message"])
        self.assertLess(names.index("wazuh-threat"), names.index("pushover"))
        match = routes[names.index("wazuh-threat")]["matchers"]
        self.assertIn('alertname =~ "WazuhUniFiThreatDetected|WazuhNotificationTest"', match)
        group, = self.rendered["PrometheusRule", "wazuh-notify"]["spec"]["groups"]
        threat, health = group["rules"]
        self.assertNotIn("pager", health["labels"])
        self.assertEqual(threat["labels"]["pager"], "true")
        for key, value in threat["labels"].items():
            self.assertIn(f'{key} = "{value}"', match)
        sink, = [r for r in config["receivers"] if r["name"] == "wazuh-threat"]
        self.assertEqual(sink["pushover_configs"][0]["priority"], "1")
        for channel in ("discord_configs", "pushover_configs"):
            item, = sink[channel]
            self.assertFalse(item["send_resolved"])
            self.assertIn("TEST ONLY", item["title"])
            self.assertIn("100211", item["message"])
            self.assertNotIn(".Alerts", str(item))
            self.assertNotIn(".Annotations", str(item))

    def test_notification_replay(self):
        record = runpy.run_path(str(APP / "custom-notify"))["record"]
        now = int(time.time())

        def event(offset=0, rule="100211", decoder="unifi-network-cef", code="200"):
            stamp = datetime.datetime.fromtimestamp(now + offset, datetime.timezone.utc)
            return {"timestamp": stamp.isoformat(timespec="milliseconds"),
                    "rule": {"id": rule}, "decoder": {"name": decoder},
                    "data": {"unifi": {"event_class": code}}, "full_log": "private-marker"}

        with tempfile.TemporaryDirectory() as tmp:
            record.__globals__["ROOT"] = Path(tmp)
            marker = Path(tmp) / "threat.prom"
            initial = "wazuh_unifi_threat_last_timestamp_seconds 0\n"
            marker.write_text(initial)
            for bad in [event(-600), event(120), event(rule="100212"), event(rule="100102"),
                        event(rule="100240", code="203"), event(rule="100241", code="545"),
                        event(rule="100242", code="546"), event(rule="100243", code="542"),
                        event(rule="100244", code="543"), event(rule="100310", code="401"),
                        event(rule="100311", code="529"), event(decoder="other"), event(code="201")]:
                record(bad)
            self.assertEqual(marker.read_text(), initial)
            record(event())
            inode = marker.stat().st_ino
            record(event())
            record(event(-30))
            self.assertEqual(marker.stat().st_ino, inode)
            self.assertEqual(marker.read_text(), f"wazuh_unifi_threat_last_timestamp_seconds {now}\n")

    def test_native_syslog(self):
        cmd = self.manager_command("""
mkdir -p /feed /run/manager-tls
touch /run/manager-tls/tls.{crt,key}
bash /entrypoint-scripts/10-input.sh
bin/wazuh-integratord
pgrep -r RSD -f '(^|/)wazuh-integratord( |$)' >/dev/null
bin/wazuh-remoted
exec framework/python/bin/python3 -
""", loopback=True)
        subprocess.run(cmd, input=Path(__file__).with_name("syslog_probe.py").read_text(),
                       text=True, timeout=420, check=True)

    def run_syslog_probe(self, filename):
        cmd = self.manager_command("""
bin/wazuh-remoted
exec framework/python/bin/python3 -
""", loopback=True)
        subprocess.run(cmd, input=Path(__file__).with_name(filename).read_text(),
                       text=True, timeout=420, check=True)

    def test_console_syslog(self):
        self.run_syslog_probe("console_probe.py")

    def test_gateway_syslog(self):
        self.run_syslog_probe("gateway_probe.py")

    def test_direct_device_syslog(self):
        self.run_syslog_probe("device_probe.py")

    def test_gateway_boundaries(self):
        # Exercise negative cases without an active low-memory cooldown.
        mem = "earlyoom[3]: mem avail: 410 of 4096 MiB ({}%)"
        cases = [(mem.format(value), None) for value in ("10", "10.00", "91.4", "100", "9x7", "-1", "")]
        cases += [
            ("unrelated[3]: mem avail: 2 of 4096 MiB ( 0.05%)", None),
            ("ips-update.sh[42]: File checksum verified for tor.list.gz.", None),
            ("service[12]: ips-update.sh[42]: File checksum failed for tor.list.gz.", None),
            ("dnsmasq[42]: using nameserver 192.0.2.1", None),
            ("dnsmasq-dhcp[42]: DHCPACK(br1) 192.0.2.1", None),
            ("systemd[1]: x.service: Succeeded.", None),
            ("systemd[1]: Started example.", None),
            ("systemd[1]: Time has been changed", "40705"),
            ("systemd[1]: x.service: Main process exited, code=exited, status=1/FAILURE", "40704"),
            ("CEF:0|Ubiquiti|UniFi Network|11.1|200|Internet Down|7|msg=test", "100211"),
            ("CEF:0|Ubiquiti|UniFi Network|11.1|201|Internet Down|7|msg=test", "100212"),
            ("CEF:0|Ubiquiti|UniFi OS|5.1|100|Internet Down|4|msg=test", "100203"),
            ("CEF:0|Ubiquiti|UniFi OS|5.1|534|Slow RADIUS Authentication|5|", "100203"),
            ("CEF:0|Ubiquiti|UniFi Network|11.1.61|534|Slow RADIUS Authentication|4|", "100317"),
            ("CEF:0|Ubiquiti|UniFi Network|11.1.61|534|Slow RADIUS Authentication Test|4|", "100201"),
            ("CEF:0|Ubiquiti|UniFi Network|11.1.61|534|Other|4|msg=|534|Slow RADIUS Authentication|", "100201"),
            ("CEF:0|Ubiquiti|UniFi Network|11.1.61|534|Internet Down|4|", "100201"),
            ("CEF:0|Ubiquiti|UniFi Network|11.1.61|535|Slow RADIUS Authentication|4|", "100201"),
            ("CEF:0|Ubiquiti|UniFi Network|11.1.61|101|Slow RADIUS Authentication|4|", "100210"),
            ("CEF:0|Ubiquiti|UniFi Network|11.1.61|534|Slow RADIUS Authentication|11|", None),
            ("dnsmasq[1]: Maximum number of concurrent DNS queries reached (max: 150)", "100309"),
            (mem.format(" 9.99"), "100303"),
        ]
        cmd = self.manager_command("exec bin/wazuh-logtest -l 10.20.66.1 2>&1")
        stream = "".join("Dec 18 12:30:00 lab " + line + "\n" for line, _ in cases)
        output = subprocess.check_output(cmd, input=stream, text=True, timeout=420)
        for (line, expected), result in zip(cases, output.split("**Phase 1:")[1:], strict=True):
            if expected:
                self.assertIn(f"id: '{expected}'", result, line)
            else:
                self.assertNotIn("**Alert to be generated.", result, line)

    def test_device_decoder_boundaries(self):
        header = "Dec 18 12:30:00 lab "
        cases = [
            ("kernel: [STA_TRACKER] DNS request timed out", "unifi-ap-dns"),
            ("hostapd: ath0: STA 00:00:5e:00:53:02 IEEE 802.11: disassociated", "unifi-ap-station"),
            (header + "kernel: unrelated status", "kernel"),
            (header + "kernel: [STA_TRACKER] DNS request timed outside", "kernel"),
            (header + "kernel: unable to assign vlan tag invalid to node", "kernel"),
            (header + "00005e005301,USW-Ultra-7.4.2: switch: DOT1X_OTHER: change", "symantec-av"),
            (header + "00005e005302,U6-IW-6.8.2: switch: DOT1X: change", "symantec-av"),
            (header + "00005e005301,USW-Ultra-7.4.2: kernel: [STA_TRACKER] DNS request timed out", "symantec-av"),
        ]
        cmd = self.manager_command("exec bin/wazuh-logtest -l 10.20.65.47 2>&1")
        output = subprocess.check_output(cmd, input="".join(m + "\n" for m, _ in cases), text=True, timeout=420)
        for (_, decoder), result in zip(cases, output.split("**Phase 1:")[1:], strict=True):
            self.assertIn(f"name: '{decoder}'", result.split("**Phase 2:")[1])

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

    def test_identity_outcomes(self):
        from test_connect import connector_cases
        from test_identity import bao_cases, cases, missed_case
        rows = cases() + bao_cases() + [missed_case()]
        expected = ["100501", "100502", "100503"] + [str(i) for i in range(100510, 100522)]
        expected.extend(str(i) for i in range(100530, 100542))
        for row, rule in connector_cases():
            rows.append(row)
            expected.append(rule)
        invalid = [rows[-1] | dict(source="authentik"), rows[0] | dict(source="warpgate"), rows[6] | dict(action="login"),
                   rows[1] | dict(event="invalid")]
        invalid.extend([rows[-1] | dict(minute_count="invalid"), rows[-1] | dict(source="onepassword_unknown")])
        data = "".join(json.dumps({"identity": row}) + "\n" for row in rows + invalid)
        for location in ("/identity/events.json", "/krt/events.json"):
            cmd = self.manager_command(f"exec bin/wazuh-logtest -l {location} 2>&1")
            phases = subprocess.check_output(cmd, input=data, text=True, timeout=120).split("**Phase 1:")[1:]
            self.assertEqual(len(phases), len(rows + invalid))
            for i, phase in enumerate(phases):
                want = [expected[i]] if i < len(rows) and location.startswith("/identity/") else []
                self.assertEqual(re.findall(r"(?m)^\s*id: '(1005(?!00)\d\d)'", phase), want)
        cmd = self.manager_command("""
mkdir -p /feed /run/manager-tls
touch /run/manager-tls/tls.{crt,key}
bash /entrypoint-scripts/10-input.sh
bin/wazuh-logcollector
exec framework/python/bin/python3 -
""")
        verify = """
import json,time
from pathlib import Path
time.sleep(2)
with open('/identity/events.json', 'a') as stream:
    for row in rows:
        print(json.dumps({'identity': row}), file=stream)
log = Path('logs/alerts/alerts.json')
for _ in range(200):
    time.sleep(.1)
    lines = log.read_text().splitlines(keepends=True) if log.exists() else []
    docs = [json.loads(line) for line in lines if line.endswith('\\n')]
    hits = [doc for doc in docs if doc.get('location') == '/identity/events.json']
    if len(hits) >= len(rows):
        break
assert sorted(d['rule']['id'] for d in hits) == sorted(expected)
assert all('full_log' not in d and 'previous_output' not in d for d in hits)
assert all(d['data']['identity'] in rows and 'identity_access' in d['rule']['groups'] for d in hits)
"""
        subprocess.run(cmd, input=f"rows={rows!r}\nexpected={expected!r}\n" + verify, text=True, timeout=120, check=True)

    def test_krt_policy_actions(self):
        base = dict(action="post", namespace="media", workload="worker", node="node-1",
                    event_time="2026-12-19T04:00:00.123456789Z")
        miner = base | dict(policy="detect-cryptominers")
        probe = base | dict(policy="krt-sentinel", namespace="siem", workload="sentinel-index")
        valid = [miner, base | dict(policy="fileflows-privilege-monitor"), probe]
        cases = list(zip(valid, ["100413", "100414", "100411"]))
        for prefix in ("sonarr", "media"):
            workload = "sonarr" if prefix == "sonarr" else "worker"
            for suffix, action, rule in (("runtime-socket", "override", "100415"),
                                         ("xmrig", "notify_enforcer", "100416")):
                match = base | dict(policy=f"{prefix}-{suffix}", action=action, workload=workload)
                valid.append(match)
                cases.extend([(match, rule), (match | dict(namespace="other"), None),
                              (match | dict(action="post"), None), (match | dict(policy="other"), None)])
        for key in miner:
            cases.append(({k: v for k, v in miner.items() if k != key}, None))
        cases.extend([(miner | dict(action="override"), None),
                      (miner | dict(namespace="siem"), None), (probe | dict(workload="other"), None)])
        for location in ("/krt/events.json", "/feed/kubernetes-audit.json"):
            cmd = self.manager_command(f"exec bin/wazuh-logtest -l {location} 2>&1")
            data = "".join(json.dumps({"krt": e}) + "\n" for e, _ in cases)
            output = subprocess.check_output(cmd, input=data, text=True, timeout=120)
            phases = output.split("**Phase 1:")[1:]
            self.assertEqual(len(phases), len(cases))
            for (_, expected), phase in zip(cases, phases):
                if location != "/krt/events.json":
                    expected = None
                ids = re.findall(r"(?m)^\s*id: '(10041[13456])'", phase)
                self.assertEqual(ids, [expected] if expected else [], phase)
        # Exercise the actual collector and no_full_log behavior without Filebeat.
        cmd = self.manager_command("""
mkdir -p /feed /run/manager-tls
touch /run/manager-tls/tls.{crt,key}
bash /entrypoint-scripts/10-input.sh
bin/wazuh-logcollector
exec framework/python/bin/python3 -
""")
        test = """
import json, time
from pathlib import Path
time.sleep(2)
with open('/krt/events.json', 'a') as f:
    for event in events:
        print(json.dumps({'krt':event}), file=f)
log = Path('logs/alerts/alerts.json')
for _ in range(200):
    time.sleep(.1)
    lines = log.read_text().splitlines(keepends=True) if log.exists() else []
    docs = [json.loads(line) for line in lines if line.endswith('\\n')]
    hits = [doc for doc in docs if doc.get('location') == '/krt/events.json']
    if len(hits) >= len(events):
        break
assert sorted(d['rule']['id'] for d in hits) == ['100411', '100413', '100414', '100415', '100415', '100416', '100416']
assert all(('tetragon_enforcement' in d['rule']['groups']) == (d['data']['krt']['action'] != 'post') for d in hits)
assert all('full_log' not in d and 'previous_output' not in d for d in hits)
assert all(d['data']['krt'] in events for d in hits)
"""
        subprocess.run(cmd, input=f"events={valid!r}\n" + test, text=True, timeout=120, check=True)

    def test_routine_level_and_groups(self):
        from test_audit import audit, context, retry_pair
        gate = context(1, "rbac", "flux_operator", "gate_binding", actorClass="service", dryRun="yes")
        backup = context(2, "sensitive", "talos", "backup", namespace="etcd-backup")
        retry, = audit.reviews(map(audit.annotate, retry_pair()), {})
        rows = [audit.annotate(gate), audit.annotate(backup), retry,
                audit.annotate(gate | dict(dryRun="no")), audit.annotate(backup | dict(namespace="other")),
                {k: v for k, v in retry.items() if k != "baseline"}]
        cmd = self.manager_command("exec bin/wazuh-logtest -l /feed/kubernetes-audit.json 2>&1")
        data = "".join(json.dumps(row) + "\n" for row in rows)
        phases = subprocess.check_output(cmd, input=data, text=True, timeout=120).split("**Phase 1:")[1:]
        self.assertEqual(len(phases), 6)
        for i, (case, rule, level) in enumerate(zip(phases, [130, 131, 132, 112, 113, 123], [3, 3, 3, 7, 6, 6])):
            self.assertIn(f"id: '100{rule}'", case)
            self.assertIn(f"level: '{level}'", case)
            self.assertIn("kubernetes_audit", case)
            self.assertEqual("kubernetes_routine" in case, i < 3)
            self.assertEqual("kubernetes_review" in case, i in (2, 5))

    def test_audit_activity(self):
        from test_audit import audit, record, NOW
        rows = [record(i, name) for i, name in enumerate(("gitops", "rbac", "denial", "access", "sensitive",
                                                          "pod", "proxy"))]
        for i in (3, 6):
            rows[i].update(stage="ResponseStarted", code="101")
        combined = list(audit.reviews(rows, {"detect-cryptominers": NOW}))
        expected = ["100114", "100112", "100101", "100110", "100113", "100111", "100115"]
        expected.extend({"gitops_rbac": "100124", "denied_access": "100123", "rbac_access": "100121",
                         "access_sensitive": "100122", "runtime": "100125"}[v["reviewKind"]] for v in combined)
        data = "".join(json.dumps(row) + "\n" for row in rows + combined)
        for path in ("/feed/kubernetes-audit.json", "/krt/events.json"):
            cmd = self.manager_command(f"exec bin/wazuh-logtest -l {path} 2>&1")
            phases = subprocess.check_output(cmd, input=data, text=True, timeout=120).split("**Phase 1:")[1:]
            self.assertEqual(len(phases), len(expected))
            for result, rule in zip(phases, expected):
                found = re.findall(r"(?m)^\s*id: '(1001[0-9]{2})'", result)
                self.assertEqual(found, [rule] if path.startswith("/feed/") else [], result)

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
