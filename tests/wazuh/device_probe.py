"""Synthetic direct-device UDP messages in the isolated Wazuh manager only."""
import json
import socket
import time
from collections import Counter
from pathlib import Path

header = "Dec 18 12:30:00 lab "
switch = "00005e005301,USW-Pro-24-PoE-7.5.4+17029: switch: "
switch_events = [
    (header + switch + "LOOP_PROT: Is looped", 100251, {"component": "LOOP_PROT"}),
    (header + switch + "DOT1X: state change", 100252, {"component": "DOT1X"}),
    (header + switch + "DOT1S: state change", 100253, {"component": "DOT1S"}),
    (header + switch + "Port:4 link up, Speed: 1000M", 100255, {"port": "4", "link": "up"}),
    ("lab 00005e005301,USW-Ultra-7.4.2: switch: port 12 link down", 100256, {"port": "12", "link": "down"}),
]
prefixes = [
    "00005e005302,U7-Pro-Max-8.7.9+19401: ",
    "U6IW,00-00-5e-00-53-02,6.8.2: ",
    "00005e005302,UAP-AC-Pro-6.8.2: ",
    "00005e005302,E7-8.7.9: ",
    "",  # kernel and hostapd pre-decoded as program names
]
dns = "kernel: [STA_TRACKER] DNS request timed out [STA: 00:00:5e:00:53:02] [DNS_TIMEOUTS: 9]"
vlan = "kernel: unable to assign vlan tag 24 to node 00:00:5e:00:53:02 (status: error)"
auth = "hostapd[42]: ath0: AP-STA-POSSIBLE-PSK-MISMATCH 00:00:5e:00:53:02"
eap = "/usr/sbin/hostapd[42]: ath0: CTRL-EVENT-EAP-FAILURE 00:00:5e:00:53:02"
station = "hostapd[42]: ath0: STA 00:00:5e:00:53:02 IEEE 802.11: associated"
leave = station.replace("associated", "disassociated")
ap_events = [header + prefixes[0] + msg for msg in (dns, vlan, auth, eap, station, leave)]
sw_events = [msg for msg, _, _ in switch_events]
expected = Counter()


def send(host, messages):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind((f"127.0.0.{host}", 0))
        for msg in messages:
            sock.sendto(f"<14>{msg} private-marker".encode(), ("127.0.0.1", 5514))
    time.sleep(0.03)


for _ in range(100):
    if "00000000:158A " in Path("/proc/net/udp").read_text():
        break
    time.sleep(0.1)
else:
    raise RuntimeError("syslog receiver did not bind")

# No controller, power unit or unrelated sender may trigger these rules.
for host in (1, 2, 3, 4, 15, 16):
    send(host, sw_events + ap_events)
for host in range(10, 15):
    send(host, ap_events + sw_events + [header + switch + x for x in (
        "DOT1X_OTHER: detail", "Port:4 link download", "Port:1234 link up", "ignored: LOOP_PROT: state",
    )])
    for _, rid, _ in switch_events:
        expected[host, rid] += 1
for i, prefix in enumerate(prefixes):
    host = 5 + i
    # Both signal types have independent per-AP timers. Vary which station event arrives first.
    activity = [station, leave] if i % 2 == 0 else [leave, station]
    send(host, sw_events + [header + prefix + msg for msg in (
        dns, dns, *activity, vlan, auth, eap, "hostapd[42]: ath0: CTRL-EVENT-EAP-SUCCESS",
        "hostapd[42]: ath0: STA 00:00:5e:00:53:02 RADIUS: Access-Request sent",
    )])
    expected[host, 100271 + i] = 1
    expected[host, 100281 + i] = 1
    expected[host, 100260] = 1
    expected[host, 100258] = 1
    expected[host, 100261] = 1

# No BSD header and no model prefix. Sample timers are already active on
# the first AP, so only the three unsampled signals should repeat.
send(5, [dns, station, vlan, auth, eap])
for rid in (100260, 100258, 100261):
    expected[5, rid] += 1

path = Path("logs/alerts/alerts.json")
for _ in range(100):
    if path.exists() and path.read_text().count("unifi_device") >= expected.total():
        break
    time.sleep(0.1)
time.sleep(1)
seen = Counter()
fields = {rid: data for _, rid, data in switch_events}
fields[100258] = {"auth": "AP-STA-POSSIBLE-PSK-MISMATCH"}
fields[100261] = {"auth": "CTRL-EVENT-EAP-FAILURE"}
for line in path.read_text().splitlines():
    alert = json.loads(line)
    if not alert.get("location", "").startswith("127."):
        continue
    host = int(alert["location"].split(".")[-1])
    rule = alert["rule"]
    rid = int(rule["id"])
    assert (host, rid) in expected, (host, rid)
    assert "full_log" not in alert
    assert not any(s in line for s in ("private-marker", "00005e00530", "00:00:5e", "00-00-5e", "ath0"))
    groups = set(rule["groups"])
    assert {"unifi", "unifi_device", "unifi_ap" if host < 10 else "unifi_switch"} <= groups
    assert ("unifi_detection" in groups) == (rid in (100258, 100260, 100261))
    assert rule["level"] == {100258: 5, 100260: 6, 100261: 5}.get(rid, 4 if 100271 <= rid <= 100275 else 3)
    assert alert.get("data", {}) == ({"unifi": fields[rid]} if rid in fields else {})
    seen[host, rid] += 1
assert seen == expected, (expected - seen, seen - expected)
