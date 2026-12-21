"""Run only inside the networkless manager fixture, with synthetic messages."""
import json
import socket
import time
from pathlib import Path

for _ in range(100):
    if "00000000:158A " in Path("/proc/net/udp").read_text():
        break
    time.sleep(0.1)
else:
    raise RuntimeError("Wazuh did not bind UDP 5514")

event = b"CEF:0|Ubiquiti|UniFi Network|11.1.61|544|Admin Accessed UniFi Network|1|UNIFIadmin=private-marker"
other = b"CEF:0|Ubiquiti|UniFi Network|11.1.61|123|Synthetic event|10|msg=private-marker"
audit = b'{"auditID":"00000000-0000-4000-8000-000000000001","stage":"ResponseComplete","code":"403"}'
target = ("127.0.0.1", 5514)
header = b"<14>Dec 15 10:22:31 lab "


def network(code, name, severity, version="10.0"):
    return f"CEF:0|Ubiquiti|UniFi Network|{version}|{code}|{name}|{severity}|msg=private-marker".encode()


detections = [
    (101, "Admin Login Failed", 5, "100210", 8),
    (200, "Threat Detected", 7, "100211", 12),
    (201, "Threat Detected and Blocked", 7, "100212", 7),
    (512, "Device Offline", 8, "100213", 8),
    (538, "STP Port Blocked", 8, "100214", 9),
]
context = [
    (203, "Blocked by Firewall", 4, "100240", 3),
    (545, "Config Created", 5, "100241", 5),
    (546, "Config Modified", 5, "100242", 5),
    (542, "Policy-Based Routing Started", 1, "100243", 3),
    (543, "Policy-Based Routing Stopped", 2, "100244", 3),
]
security = [network(code, name, severity) for code, name, severity, _, _ in detections + context]
prefixed_context = [
    header + network(code, name if code not in (542, 543) else name.replace("-", " ").upper().replace(" ", "_"),
                     severity, "11.1.61")
    for code, name, severity, _, _ in context
]
# A title in the extension cannot override a different or legacy header.
fallback = [
    network(545, "Admin Made Config Changes", 5, "9.3.33") +
    b" CEF:0|Ubiquiti|UniFi Network|11.1.61|545|Config Created|5|",
    header + network(546, "Config Created", 5) + b" |546|Config Modified|",
    network(542, "Policy-Based Routing Stopped", 1) + b" |542|Policy-Based Routing Started|",
    header + network(543, "Policy-Based Routing Stopped Later", 2),
]
restart = (b"procd: Process '/usr/sbin/hostapd -P /var/run/hostapd/wifi0ap1.pid private-marker.cfg'"
           b" exited with status 256 - scheduling for restart (PID: 42)")
timed_restart = (b"procd: Process '/usr/sbin/hostapd /etc/private-marker.cfg' (pid 42, uid 0, pending 0, crashes 5)"
                 b" exited after 0 seconds with status 256. Scheduling for restart (no alert sent)")
device_header = header + b"U7PG2,00-00-00-00-00-00,6.8.2: "
ac_header = header + b"aa00bb11cc22,Example-AP-X2-6.8.2+1234: "
driver_failure = b"hostapd: private-marker driver initialization failed."
ac_driver = b"/usr/sbin/hostapd[12345]: private-marker driver initialization failed."
console = other.replace(b"Network", b"OS")
protect = other.replace(b"Network", b"Protect")
drive = other.replace(b"Network", b"Drive")
gateway, nvr, nas = "127.0.0.1", "127.0.0.3", "127.0.0.4"
# A direct device may trigger a stock rule, but cannot impersonate a console or the audit file.
device = "127.0.0.5"
login = header + b"sshd[42]: Accepted publickey for synthetic from 192.0.2.10 port 4567 ssh2"
aps = [f"127.0.0.{i}" for i in range(5, 10)]
for source, messages in [
    ("127.0.0.10", [header + restart, header + driver_failure, ac_header + restart, ac_header + ac_driver, *security]),
    (gateway, [header + restart, device_header + driver_failure, *security, header + security[1],
               network(401, "WiFi Client Disconnected", 2), *fallback,
               *prefixed_context]),
    (nvr, [*security, header + restart]),
    (nas, [*security, header + restart]),
    ("127.0.0.2", [other, console, protect, drive, login]),
    (device, [other, event, console, protect, drive, audit, login]),
    (gateway, [event.replace(b"Ubiquiti", b"Other"), event.replace(b"544", b"invalid"),
               event.replace(b"|1|", b"|11|"), audit, event, header + event, b"<14>" + other,
               console, protect, drive, console.replace(b"OS|", b"Unknown|")]),
    (nvr, [header + console, protect, header + protect, drive, event, audit]),
    (nas, [console, drive, header + drive, event, protect, audit, drive.replace(b"123", b"invalid")]),
    (gateway, [console.replace(b"|10|", b"|7|"), console.replace(b"|10|", b"|8|")]),
    (nvr, [protect.replace(b"|10|", b"|7|")]),
    (nas, [drive.replace(b"|10|", b"|7|")]),
    *[(ap, [header + restart.replace(b"256", b"0"), header + restart.replace(b"hostapd", b"other"),
            header + b"hostapd: normal operation", *security]) for ap in aps],
]:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
        sender.bind((source, 0))
        for message in messages:
            sender.sendto(message, target)
        # Pace batches to keep the loopback UDP buffer from dropping later AP fixtures.
        time.sleep(0.02)

expected = [
    *((gateway, rid, "Network", str(code), str(severity)) for code, _, severity, rid, _ in detections),
    *[(gateway, rid, "Network", str(code), str(severity)) for code, _, severity, rid, _ in context] * 2,
    *((gateway, "100201", "Network", code, severity)
      for code, severity in [("545", "5"), ("546", "5"), ("542", "1"), ("543", "2")]),
    (gateway, "100211", "Network", "200", "7"),
    (gateway, "100201", "Network", "401", "2"),
    (gateway, "100203", "OS", "123", "7"),
    (gateway, "100215", "OS", "123", "8"),
    (nvr, "100204", "Protect", "123", "7"),
    (nas, "100205", "Drive", "123", "7"),
    (gateway, "100201", "Network", "123", "10"),
    *[(gateway, "100202", "Network", "544", "1")] * 2,
    *((src, "100215", "OS", "123", "10") for src in (gateway, nvr, nas)),
    *[(nvr, "100216", "Protect", "123", "10")] * 2,
    *[(nas, "100217", "Drive", "123", "10")] * 2,
]
path = Path("logs/alerts/alerts.json")
expected_ap = {(ap, str(base + i)): decoder
               for base, decoder in [(100221, "unifi-ap-restart"), (100231, "unifi-ap-driver")]
               for i, ap in enumerate(aps)}
pairs = [
    (header + restart, header + driver_failure),
    (header + timed_restart, header + ac_driver),
    (ac_header + restart, ac_header + ac_driver),
    (b"<13>" + restart, b"<13>" + driver_failure),
    (device_header + timed_restart, device_header + driver_failure),
]


def send_ap_events(repetitions):
    for ap, pair in zip(aps, pairs, strict=True):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
            sender.bind((ap, 0))
            for message in pair * repetitions:
                sender.sendto(message, target)
        time.sleep(0.02)


# Establish each per-AP ignore window before testing the repeat burst. Concurrent
# first hits can race in analysisd. Keep the exact one-alert-per-rule assertion.
send_ap_events(1)
for _ in range(100):
    if path.exists():
        contents = path.read_bytes().split(b"\n")[:-1]  # Skip any partial final write.
        rows = [json.loads(line) for line in contents if line]
        seen = {(row.get("location"), row["rule"]["id"]) for row in rows}
        if expected_ap.keys() <= seen and sum(
                row.get("decoder", {}).get("name", "").startswith(("unifi-network-", "unifi-console-"))
                for row in rows) >= len(expected):
            break
    time.sleep(0.1)
else:
    raise TimeoutError("Waiting for expected UniFi alerts timed out")
send_ap_events(9)
time.sleep(1)
observed = []
device_rules = []
ap_alerts = []
levels = {rid: level for _, _, _, rid, level in detections}
levels.update({"100215": 9, "100216": 9, "100217": 9})
context_levels = {rid: level for _, _, _, rid, level in context}
for line in path.read_text().splitlines():
    alert = json.loads(line)
    src = alert.get("location", "")
    if not src.startswith("127."):
        continue
    rule = alert["rule"]
    if rule["id"].startswith(("10022", "10023")):
        assert alert["decoder"]["name"] == expected_ap[(src, rule["id"])]
        assert "full_log" not in alert and "private-marker" not in line and "aa00bb11cc22" not in line
        assert "unifi_detection" in rule["groups"] and rule["level"] == 8
        ap_alerts.append((src, rule["id"]))
        continue
    if src == device:
        device_rules.append(alert["rule"]["id"])
        continue
    assert "full_log" not in alert and "private-marker" not in line, alert["rule"]["id"]
    assert rule["level"] == levels.get(rule["id"], context_levels.get(rule["id"], 3))
    assert ("unifi_detection" in rule["groups"]) == (rule["id"] in levels)
    assert ("unifi_config_change" in rule["groups"]) == (rule["id"] in {"100241", "100242"})
    assert ("unifi_firewall_block" in rule["groups"]) == (rule["id"] == "100240")
    assert ("unifi_policy_routing" in rule["groups"]) == (rule["id"] in {"100243", "100244"})
    data = alert["data"]["unifi"]
    product = data.get("product", "Network")
    decoder = "unifi-network-cef" if product == "Network" else "unifi-console-cef"
    assert alert["decoder"]["name"] == decoder
    fields = {"event_class", "severity"}
    if product != "Network":
        fields.add("product")
    assert set(data) == fields
    assert "unifi" in alert["rule"]["groups"]
    assert "unifi_" + product.lower() in alert["rule"]["groups"]
    observed.append((src, alert["rule"]["id"], product, data["event_class"], data["severity"]))
assert sorted(observed) == sorted(expected), observed
assert device_rules == ["5715"], device_rules
assert sorted(ap_alerts) == sorted(expected_ap), ap_alerts

marker = Path("notify/threat.prom")
for _ in range(120):
    if int(marker.read_text().split()[1]) > 0:
        break
    time.sleep(0.1)
else:
    raise TimeoutError("No threat signal from the native Wazuh integration")
metric, stamp = marker.read_text().split()
assert metric == "wazuh_unifi_threat_last_timestamp_seconds" and abs(time.time() - int(stamp)) < 60
