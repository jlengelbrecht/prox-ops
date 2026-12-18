"""Exercise the real syslog receiver on isolated loopback addresses with synthetic data."""
from collections import Counter
import json
from pathlib import Path
import socket
import time

header = "Dec 18 12:30:00 lab "
ips = "ips-update.sh[42]: File checksum failed for /run/ips/rules/"
service = "systemd[1]: private-marker.service: Failed with result 'exit-code'."
dhcp = "dnsmasq-dhcp[7]: no address range available for DHCP request via private-marker"
dns = "dnsmasq[7]: Maximum number of concurrent DNS queries to private-marker.test reached (max: 150)"
memory = "earlyoom[123]: mem avail: 390 of 4096 MiB ( 9.52%), swap free: private-marker"
signals = [
    (100301, 5, ips + "tor.list.gz."),
    (100303, 8, memory),
    (100305, 6, service),
    (100307, 6, dhcp),
    (100309, 6, dns),
]
titles = [
    (100310, 10, 401, "Honeypot Triggered"),
    (100311, 10, 529, "WiFi Impersonation Detected"),
    (100312, 8, 100, "Internet Down"),
    (100313, 3, 107, "Internet Restored"),
    (100314, 6, 500, "WAN Failover"),
    (100315, 4, 501, "High Latency Detected"),
    (100316, 4, 502, "Packet Loss Detected"),
    (100317, 6, 534, "Slow RADIUS Authentication"),
]


def cef(code, title):
    return f"CEF:0|Ubiquiti|UniFi Network|11.1.61|{code}|{title}|5|msg=private-marker"


def send(host, lines):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind((f"127.0.0.{host}", 0))
        for line in lines:
            sock.sendto(f"<14>{line}".encode(), ("127.0.0.1", 5514))
    time.sleep(0.04)


for _ in range(100):
    if "00000000:158A " in Path("/proc/net/udp").read_text():
        break
    time.sleep(0.1)
else:
    raise RuntimeError("syslog receiver did not bind")

network = [cef(code, title) for _, _, code, title in titles]
raw = [msg for _, _, msg in signals]
for host in (2, 3, 4, 5, 10, 15, 16):
    send(host, [header + msg for msg in raw + network] + raw + [header + "lab " + msg for msg in raw])
# Legacy 401 can also be a client event. Neither extension text nor a title
# prefix may upgrade an ordinary event to a gateway alert.
send(1, [cef(401, "WiFi Client Disconnected") + " |401|Honeypot Triggered|",
         header + cef(500, "WAN Failover Test"), cef(100, "Internet Downstream")])
for prefix in ("", header):
    send(1, [prefix + msg for msg in network])
for prefix in (header, header + "lab ", ""):
    send(1, [prefix + msg for msg in raw])
# A fourth checksum failure must not retain earlier raw lines in previous_output.
send(1, [header + ips + "tor.list.gz.", header + ips + "alien.list.gz.",
         header + ips + "private-marker.list.gz.", header + "systemd[1]: Failed to start private-marker."])

levels = {rid: level for rid, level, *_ in signals + titles}
expected = Counter({rid: 2 for rid, *_ in titles})
expected.update({100301: 6, 100303: 1, 100305: 4, 100307: 1, 100309: 1, 100201: 3})
path = Path("logs/alerts/alerts.json")
for _ in range(120):
    if path.exists() and path.read_text().count("unifi_gateway") >= expected.total() - 3:
        break
    time.sleep(0.1)
time.sleep(1)
seen = Counter()
lists = Counter()
for line in path.read_text().splitlines():
    alert = json.loads(line)
    if not alert.get("location", "").startswith("127."):
        continue
    rule = alert["rule"]
    rid = int(rule["id"])
    assert alert["location"] == "127.0.0.1" and rid in expected, (alert["location"], rid)
    assert not {"full_log", "previous_output"} & alert.keys()
    assert "private-marker" not in line and "/run/ips/" not in line
    assert rule["level"] == levels.get(rid, 3)
    assert "unifi" in rule["groups"]
    assert ("unifi_gateway" in rule["groups"]) == (rid != 100201)
    assert ("unifi_detection" in rule["groups"]) == (rid not in (100201, 100313))
    data = alert.get("data", {})
    assert ("unifi_radius" in rule["groups"]) == (rid == 100317)
    if rid == 100317:
        assert "unifi_availability" in rule["groups"]
        assert "unifi_authentication_failed" not in rule["groups"]
        assert data == {"unifi": {"event_class": "534", "severity": "5"}}
    if rid == 100301:
        name = data.get("unifi", {}).get("ips_list")
        assert data == ({"unifi": {"ips_list": name}} if name else {})
        lists[name] += 1
    elif rid >= 100310 or rid == 100201:
        assert set(data) == {"unifi"}
        assert set(data["unifi"]) == {"event_class", "severity"}
    else:
        assert data == {}
    seen[rid] += 1
assert seen == expected, (expected - seen, seen - expected)
assert lists == Counter({"tor": 4, "alien": 1, None: 1}), lists
