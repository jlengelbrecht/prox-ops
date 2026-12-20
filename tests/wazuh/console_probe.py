"""Exercise console sender, product and privacy boundaries on isolated loopback."""
from collections import Counter
import json
from pathlib import Path
import socket
import time


gateway, nvr, nas = 1, 3, 4
header = "Dec 18 12:30:00 lab "
models = {gateway: "", nvr: "NVR Pro ", nas: "UNAS Pro 8 "}
os_signals = [
    (1000, "Admin Accessed UniFi OS", 100320, 3),
    (1004, "Admin Created New Config", 100321, 5),
    (1005, "Admin Modified Config", 100321, 5),
    (1005, "Admin Changed Config", 100321, 5),
    (1005, "Admin Updated Config", 100321, 5),
    (1007, "Admin Removed Config", 100321, 5),
    (1018, "User Activated", 100322, 8),
]
protect_signals = [
    (2161, "smartDetectTamper", 100323, 9),
    (2150, "deviceDisconnected", 100324, 6),
    (2103, "deviceConnected", 100325, 3),
    (2308, "adminActivity", 100326, 5),
    (2161, "smartAudioDetect", 100327, 5),
]
expected = Counter()


def emit(host, product, code, title, rid=None, level=3, severity=3, prefix="", extra=""):
    line = f"<14>{prefix}CEF:0|Ubiquiti|UniFi {product}|7.1.83|{code}|{title}|{severity}|msg=private-marker{extra}"
    source = f"127.0.0.{host}"
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind((source, 0))
        sock.sendto(line.encode(), ("127.0.0.1", 5514))
    if rid is not None:
        expected[source, product, str(code), str(severity), rid, level] += 1


for _ in range(100):
    if "00000000:158A " in Path("/proc/net/udp").read_text():
        break
    time.sleep(0.1)
else:
    raise RuntimeError("syslog receiver did not bind")

for host in (gateway, nvr, nas, 2, 5, 10, 15):
    for prefix in ("", header, header + models.get(host, "NVR Pro ")):
        if host not in models:
            emit(host, "OS", 1018, "User Activated", prefix=prefix)
        if host != nvr:
            emit(host, "Protect", 2161, "smartDetectTamper", prefix=prefix)
        if host != nas:
            emit(host, "Drive", 1018, "User Activated", severity=9, prefix=prefix)

for host, model in models.items():
    for prefix in dict.fromkeys(("", header, header + model)):
        for signal in os_signals:
            emit(host, "OS", *signal, prefix=prefix)
        emit(host, "OS", 1, "Test", 100203, prefix=prefix)
        emit(host, "OS", 1000, "User Activated", 100203, prefix=prefix)
        emit(host, "OS", 1005, "Admin Removed Config", 100203, prefix=prefix)
        emit(host, "OS", 1000, "Admin Accessed UniFi OS", 100215, 9, 8, prefix)
        if host == nas:
            emit(host, "Drive", 2150, "deviceDisconnected", 100205, prefix=prefix)
            emit(host, "Drive", 1018, "User Activated", 100217, 9, 10, prefix)
    time.sleep(0.05)

for prefix in ("", header, header + "NVR Pro ", "lab UNVR Pro "):
    for signal in protect_signals:
        # Distinguish the two class 2161 cases in the per-severity counters.
        severity = 4 if signal[1] == "smartAudioDetect" else 7
        emit(nvr, "Protect", *signal, severity=severity, prefix=prefix)
    emit(nvr, "Protect", 2161, "smartDetectTamper", 100216, 9, 8, prefix)
    emit(nvr, "Protect", 2103, "deviceConnected", 100216, 9, 9, prefix)
    emit(nvr, "Protect", 2161, "smartDetectZone", 100204, prefix=prefix,
         extra=" |2150|deviceDisconnected|5| smartDetectTamper")
    emit(nvr, "Protect", 2150, "deviceDisconnectedTest", 100204, prefix=prefix)
    emit(nvr, "Protect", 2159, "smartDetectTamper", 100204, prefix=prefix)
    emit(nvr, "Protect", 2161, "smartDetectTamper", severity=11, prefix=prefix)
    emit(nvr, "Protect", "2161x", "smartDetectTamper", prefix=prefix)
    time.sleep(0.05)
for prefix in (header + "agent: msg=", "msg=NVR Pro ", header + "other text "):
    emit(nvr, "Protect", 2161, "smartDetectTamper", prefix=prefix)

path = Path("logs/alerts/alerts.json")
for _ in range(120):
    if path.exists() and path.read_text().count('"unifi_console"') >= expected.total():
        break
    time.sleep(0.1)
time.sleep(1)
seen = Counter()
for line in path.read_text().splitlines():
    alert = json.loads(line)
    source = alert.get("location", "")
    if not source.startswith("127."):
        continue
    assert "private-marker" not in line
    assert not {"full_log", "previous_output"} & alert.keys()
    assert alert["decoder"]["name"] == "unifi-console-cef"
    assert set(alert["data"]) == {"unifi"}
    fields = alert["data"]["unifi"]
    assert set(fields) == {"product", "event_class", "severity"}
    rule = alert["rule"]
    rid = int(rule["id"])
    product = fields["product"]
    assert {"unifi", "unifi_console", "unifi_" + product.lower()} <= set(rule["groups"]), rid
    assert ("unifi_detection" in rule["groups"]) == (rid in (100215, 100216, 100217, 100322, 100323, 100324))
    assert ("unifi_console_audit" in rule["groups"]) == (rid in (100320, 100321, 100322, 100326))
    seen[source, product, fields["event_class"], fields["severity"], rid, rule["level"]] += 1
assert seen == expected, (expected - seen, seen - expected)
