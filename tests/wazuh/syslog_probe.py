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

event = b"CEF:0|Ubiquiti|UniFi Network|9.3.33|544|Admin Accessed UniFi Network|1|UNIFIadmin=private-marker"
other = b"CEF:0|Ubiquiti|UniFi Network|9.3.33|123|Synthetic event|10|msg=private-marker"
audit = b'{"auditID":"00000000-0000-4000-8000-000000000001","stage":"ResponseComplete","code":"403"}'
target = ("127.0.0.1", 5514)
with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as denied:
    denied.bind(("127.0.0.2", 0))
    denied.sendto(other.replace(b"|123|", b"|987|"), target)
with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
    for message in (event.replace(b"Ubiquiti", b"Other"), event.replace(b"544", b"invalid"),
                    event.replace(b"|1|", b"|11|"), audit, event, b"<14>Dec 15 10:22:31 lab " + event,
                    b"<14>" + other):
        sender.sendto(message, target)

path = Path("logs/alerts/alerts.json")
for _ in range(100):
    if path.exists() and path.read_text().count("unifi-network-cef") >= 3:
        break
    time.sleep(0.1)
time.sleep(1)  # Let late negative controls reach the alert writer.
observed = []
for line in path.read_text().splitlines():
    alert = json.loads(line)
    if alert["location"] not in ("127.0.0.1", "127.0.0.2"):
        continue
    assert alert["location"] == "127.0.0.1"
    assert "full_log" not in alert and "private-marker" not in line
    assert alert["decoder"]["name"] == "unifi-network-cef"
    data = alert["data"]["unifi"]
    assert set(data) == {"event_class", "severity"}
    observed.append((alert["rule"]["id"], data["event_class"], data["severity"]))
assert sorted(observed) == [("100201", "123", "10"), ("100202", "544", "1"), ("100202", "544", "1")], observed
