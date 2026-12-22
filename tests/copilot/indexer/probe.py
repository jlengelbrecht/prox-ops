"""Executed inside the disposable CoPilot backend."""
import json
from pathlib import Path
import secrets
import socket
import ssl
import sys

import httpx

local, ca, phase, *mode = json.load(sys.stdin)
separate = mode == ["internal"]
expected = {"lo", "eth0"} if separate else {"lo"}
assert __debug__ and {i for _, i in socket.if_nameindex()} == expected
with open("/proc/net/route") as routes:
    assert all(row.split()[1] != "00000000" for row in list(routes)[1:])
host = "wazuh-indexer-monitor.siem.svc.cluster.local" if separate else "127.0.0.1"
username = "monitor" if separate else "fixture"
edge = httpx.Client(base_url="http://127.0.0.1:19200", auth=(username, local), timeout=10, trust_env=False)
c = httpx.Client(base_url="http://127.0.0.1:5000/api", timeout=20, trust_env=False)
pw = Path("/run/first-login/admin").read_text().strip()
c.headers["Authorization"] = "Bearer " + c.post("/auth/login", json={
    "username": "admin", "password": pw}).raise_for_status().json()["token"]
if phase == "revoked":
    assert edge.get("/_cluster/health").status_code == 502
    result = c.get("/wazuh_indexer/health")
    assert result.status_code in (500, 502, 503) and "cluster_name" not in result.text
    print("PASS verified CoPilot connector loses access after gateway withdrawal")
    sys.exit(0)
health = "/_cluster/health"
indices = "/_cat/indices?format=json"
allocation = "/_cat/allocation?format=json"
allowed = "wazuh-alerts-4.x-2026.01.01"
if separate:
    with socket.socket() as peer:
        peer.settimeout(2)
        assert peer.connect_ex((host, 9200)) != 0
    print("PASS no direct remote Indexer listener")
unauthorized = 403 if separate else 401
assert edge.get(health, auth=None).status_code == unauthorized
assert edge.get(health, auth=(username, secrets.token_hex(12))).status_code == unauthorized
with httpx.Client(verify=ssl.create_default_context(cadata=ca), trust_env=False) as no_cert:
    assert no_cert.get(f"https://{host}:19443" + health, auth=(username, local)).status_code in (400, 403)
assert edge.get(health).raise_for_status().json()["number_of_nodes"] == 1
stats, = edge.get(indices).raise_for_status().json()
assert set(stats) == {"index", "docs.count", "store.size", "rep", "health"}
assert stats["index"] == allowed and stats["docs.count"] == "1"
node, = edge.get(allocation).raise_for_status().json()
assert set(node) == {"disk.used", "disk.avail", "disk.total", "disk.percent", "node"}
for path in ("/", "/_cluster/state", "/_nodes/stats", "/_cat/indices", indices + "&h=*", "/_search",
             "/gl-events*/_alias", "/_plugins/_security/api/roles", "/wazuh*/_settings", health + "?level=indices"):
    assert edge.get(path).status_code == 403, path
for verb in ("POST", "PUT", "PATCH", "DELETE", "HEAD"):
    assert edge.request(verb, health).status_code == 403, verb
assert edge.request("GET", health, content=b"{}").status_code == 403
assert edge.put("/" + allowed + "/_settings", json={"index.mapping.total_fields.limit": 2000}).status_code == 403
print("PASS mTLS, Basic, exact fields and paths, denied extra queries, bodies and writes")

customer = {"customer_code": "homelab", "customer_name": "Homelab",
            "contact_first_name": "Homelab", "contact_last_name": "Operator"}
if phase == "connect":
    assert c.post("/customers", json=customer).raise_for_status().json()["success"]
rows = c.get("/customers").raise_for_status().json()["customers"]
assert len(rows) == 1 and rows[0]["customer_code"] == "homelab" and not rows[0]["is_provisioned"]
print("PASS single unprovisioned customer")
ident = next(i["id"] for i in c.get("/connectors").json()["connectors"]
             if i["connector_name"] == "Wazuh-Indexer")
settings = {"connector_url": str(edge.base_url).rstrip("/"), "connector_username": username,
            "connector_password": local}
assert c.put(f"/connectors/{ident}", json=settings).json()["connector"]["connector_verified"]


def read(endpoint):
    data = c.get("/wazuh_indexer/" + endpoint).raise_for_status().json()
    assert data["success"]
    return data


assert read("health")["cluster_health"]["cluster_name"] == "wazuh"
row, = read("indices")["indices_stats"]
assert row["index"] == allowed and row["docs_count"] == "1"
assert read("allocation")["node_allocation"][0]["node"] == "wazuh-indexer"
print("PASS native connector verified, Overview health, index list and allocation")
resize = c.post("/scheduler/jobs/run/resize_wazuh_index_fields")
assert resize.raise_for_status().json()["success"]
print("Scheduler reported success. Check actual Indexer state independently.")
