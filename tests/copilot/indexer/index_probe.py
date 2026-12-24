"""Executed inside the temporary Indexer only."""
import base64
import json
import socket
import ssl
import sys
import urllib.error
import urllib.request

admin, reader, phase, *mode = json.load(sys.stdin)
expected = {"lo", "eth0"} if mode == ["internal"] else {"lo"}
assert __debug__ and {i for _, i in socket.if_nameindex()} == expected
with open("/proc/net/route") as routes:
    assert all(row.split()[1] != "00000000" for row in list(routes)[1:])
context = ssl.create_default_context(cafile="/fixture/ca.crt")


def call(path, method="GET", body=None, seed=False):
    auth = ("admin:" + admin if seed else "copilot_overview:" + reader).encode()
    req = urllib.request.Request("https://127.0.0.1:9200" + path, method=method, headers={
        "Authorization": "Basic " + base64.b64encode(auth).decode(), "Content-Type": "application/json"},
        data=None if body is None else json.dumps(body).encode())
    try:
        with urllib.request.urlopen(req, context=context, timeout=10) as res:
            return res.status, json.load(res)
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


allowed = "wazuh-alerts-4.x-2026.01.01"
other = "wazuh-alerts-4.x-2026.01.02"
for name in (allowed, other):
    if phase == "seed":
        settings = {"number_of_replicas": 0, "mapping.total_fields.limit": 1000}
        assert call("/" + name, "PUT", {"settings": settings}, True)[0] == 200
        assert call("/" + name + "/_doc/1?refresh=true", "PUT", {"marker": name}, True)[0] == 201
    status, data = call("/" + name + "/_settings?flat_settings=true", seed=True)
    assert status == 200 and data[name]["settings"]["index.mapping.total_fields.limit"] == "1000"
    assert call("/" + name + "/_doc/1", seed=True)[1]["_source"] == {"marker": name}

if phase == "seed":
    assert call("/" + allowed + "/_stats")[0] == 200
    assert call("/" + other + "/_stats")[0] == 403
    assert call("/" + allowed + "/_search")[0] == 403
    assert call("/" + allowed + "/_doc/1")[0] == 403
    assert call("/" + allowed + "/_doc/1", "PUT", {"marker": "blocked"})[0] == 403
    assert call("/" + allowed + "/_settings", "PUT", {"index.mapping.total_fields.limit": 2000})[0] == 403
    print("PASS Indexer RBAC denies other index stats, reads, search, document and settings writes")
else:
    print("PASS both documents and field limits unchanged after CoPilot resize job")

if phase in ("withdraw", "restore"):
    roles = [] if phase == "withdraw" else ["copilot_overview"]
    body = {"password": reader, "opendistro_security_roles": roles}
    status, _ = call("/_plugins/_security/api/internalusers/copilot_overview", "PUT", body, True)
    assert status in (200, 201), status
    assert call("/_cluster/health")[0] == (403 if not roles else 200)
    print("PASS native reader role " + phase)
