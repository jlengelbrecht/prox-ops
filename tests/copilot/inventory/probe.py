"""Execute only inside the newly created offline pod, via rehearse.py."""
import secrets
import socket
import ssl
import time
from pathlib import Path

import httpx

if not __debug__ or {i for _, i in socket.if_nameindex()} != {"lo"}:
    raise SystemExit("Requires enabled assertions and an isolated loopback network")
bootstrap, reader, cert, ca = fixture  # noqa: F821  injected via stdin
tls = ssl.create_default_context(cadata=cert)
w = httpx.Client(base_url="https://localhost:55000", verify=tls, timeout=10, trust_env=False)
c = httpx.Client(base_url="http://127.0.0.1:5000/api", timeout=25, trust_env=False)
pw = Path("/run/first-login/admin").read_text().strip()
token = c.post("/auth/login", json={"username": "admin", "password": pw}).json()["token"]
c.headers["Authorization"] = "Bearer " + token


def job(name):
    return c.get("/scheduler/" + name).raise_for_status().json()["job"]


def run(name):
    return c.post("/scheduler/jobs/run/" + name)


prune = "prune_audit_log"
collect = "invoke_alert_creation_collect"
sync = "agent_sync"
assert job(prune)["time_interval"] == 1440 and not job(prune)["last_success"]
assert run(prune).status_code == 200 and not job(prune)["last_success"]
assert c.put("/scheduler/update/" + prune, params={"time_interval": 1}).json()["success"]
for name in (sync, collect):
    assert run(name).status_code == 500 and not job(name)["last_success"]
print("PASS disconnected failures and daily job pending before first automatic run")

for attempt in range(30):
    try:
        response = w.post("/security/user/authenticate", auth=("wazuh-wui", bootstrap))
        break
    except httpx.ConnectError:
        if attempt == 29:
            raise
        time.sleep(1)
w.headers["Authorization"] = "Bearer " + response.raise_for_status().json()["data"]["token"]


def create(path, body=None):
    result = w.post(path, json=body).raise_for_status().json()
    assert result["error"] == 0
    data = result["data"]
    return data.get("affected_items", [data])[0]


allowed = create("/agents", {"name": "lab-allowed", "ip": "192.0.2.10"})
create("/agents", {"name": "lab-denied", "ip": "192.0.2.11"})
uid = create("/security/users", {"username": "labcopilot", "password": reader})["id"]
rid = create("/security/roles", {"name": "lab_inventory"})["id"]
policy = {"actions": ["agent:read"], "resources": ["agent:id:" + allowed["id"]], "effect": "allow"}
pid = create("/security/policies", {"name": "lab_one", "policy": policy})["id"]
create(f"/security/roles/{rid}/policies?policy_ids={pid}")
create(f"/security/users/{uid}/roles?role_ids={rid}")
time.sleep(3)  # Manager invalidates earlier tokens after RBAC edits.
# Verify the upstream rejects clients without the lab client certificate.
client_tls = ssl.create_default_context(cadata=ca)
with socket.create_connection(("127.0.0.1", 55443), timeout=5) as raw:
    with client_tls.wrap_socket(raw, server_hostname="manager.test") as peer:
        peer.sendall(b"GET /security/user/authenticate HTTP/1.1\r\nHost: manager.test\r\nConnection: close\r\n\r\n")
        assert peer.recv(100).split()[1] in (b"400", b"403")
print("PASS no client certificate denied")

edge = httpx.Client(base_url="http://127.0.0.1:55001", trust_env=False, timeout=10)
auth = "/security/user/authenticate"
inventory = "/agents?limit=500"
for attempt in range(10):
    jwt = edge.get(auth).raise_for_status().json()["data"]["token"]
    edge.headers["Authorization"] = "Bearer " + jwt
    r = edge.get(inventory)
    if r.status_code != 401:
        break
    time.sleep(2)
rows = r.raise_for_status().json()["data"]["affected_items"]
assert [a["name"] for a in rows] == ["lab-allowed"]
for path in ("/agents", "/agents/" + allowed["id"] + "/key", "/manager/configuration",
             inventory + "&select=*", auth + "?raw=true", "/security/users", "/active-response"):
    assert edge.get(path).status_code == 403
for verb in ("POST", "PUT", "DELETE"):
    assert edge.request(verb, inventory).status_code == 403
print("PASS scoped inventory, denied key path, extra routes, unexpected query and write verbs")

ident = next(i["id"] for i in c.get("/connectors").json()["connectors"]
             if i["connector_name"] == "Wazuh-Manager")
settings = {"connector_url": str(edge.base_url).rstrip("/"), "connector_username": "fixture",
            "connector_password": secrets.token_hex(16)}
assert c.put(f"/connectors/{ident}", json=settings).json()["connector"]["connector_verified"]
for _ in range(2):
    assert run(sync).raise_for_status().json()["success"]
    rows = c.get("/agents").raise_for_status().text
    assert rows.count("lab-allowed") == 1 and "lab-denied" not in rows
assert job(sync)["last_success"] and not job(collect)["last_success"]
assert run("refresh_sidebar_indicators").raise_for_status().json()["success"]
checks = c.get("/status/sidebar").raise_for_status().json()["indicators"]
assert next(i for i in checks if i["id"] == sync)["status"] == "ok"
print("PASS two agent syncs, one permitted agent, sidebar healthy for agent sync, collector still disconnected")
for _ in range(40):
    if job(prune)["last_success"]:
        break
    time.sleep(2)
assert job(prune)["last_success"]
print("PASS scheduled audit cleanup recorded success on shorter lab interval")
