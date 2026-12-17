"""One-time UniFi discovery refresh. Never print credentials or response bodies."""
import http.client
import json
from pathlib import Path
import sys

SERVICE = "unifi_network"
PROVIDER = "/custom-mcp/" + SERVICE
RUNTIME = "omarchy-ai-access"
ENDPOINT = "http://unifi-mcp:3000/mcp"
CURRENT = {"homelab_approval_status", "unifi_list_devices", "unifi_get_device_details",
           "unifi_list_clients", "unifi_list_networks"}
EXTRA = {"unifi_list_firewall_zones", "unifi_list_firewall_policies", "unifi_get_firewall_policy_order",
         "unifi_list_firewall_groups", "unifi_list_routes", "unifi_list_active_routes",
         "unifi_list_traffic_routes", "unifi_list_events", "unifi_get_traffic_flows"}


class Stop(Exception):
    pass


def require(condition, reason):
    if not condition:
        raise Stop(reason)


def request(path, method="GET", body=None):
    # No redirects, HTTP proxy environment, dynamic hosts, query strings or credentials in logs.
    token = Path("/auth/token").read_text().strip()
    conn = http.client.HTTPConnection("open-connector.mcp.svc", 3000, timeout=12)
    try:
        conn.request(method, "/api" + path, json.dumps(body) if body is not None else None,
                     {"Content-Type": "application/json", "Authorization": "Bearer " + token})
        reply = conn.getresponse()
        require(reply.status in (200, 201), "management request failed")
        return json.loads(reply.read(4 * 1024 * 1024))
    finally:
        conn.close()


def validate_grants(tokens, cid):
    require(isinstance(tokens, list), "invalid runtime list")
    targets = 0
    for token in tokens:
        allowed, blocked, connections = (token[k] for k in ("allowedActions", "blockedActions", "allowedConnections"))
        for values in (allowed, blocked, connections):
            require(isinstance(values, list) and all(isinstance(v, str) and v for v in values), "invalid grant")
        accessible = not connections or cid in connections or token.get("allowConnect")

        def permits(action):
            rules = {"*", SERVICE + ".*", SERVICE + "." + action}
            return (not allowed or rules.intersection(allowed)) and not rules.intersection(blocked)

        if token["name"] == RUNTIME:
            targets += 1
            require(not token.get("scope") and allowed and cid in connections and
                    all(permits(a) for a in CURRENT | EXTRA), "unexpected target grant")
        elif accessible:
            require(not any(permits(a) for a in EXTRA), "another runtime could inherit access")
    require(targets == 1, "missing or ambiguous target")


def inspect():
    items = request("/connections")
    matches = [c for c in items if c["service"] == SERVICE]
    require(len(matches) == 1, "missing or ambiguous connection")
    connection = matches[0]
    cid = connection["id"]
    require(isinstance(cid, str) and cid and connection["connectionName"] == RUNTIME and
            connection.get("configured") is True and not connection.get("scope"), "unexpected connection")
    catalog = request(PROVIDER)
    require(catalog["service"] == SERVICE and catalog["endpoint"] == ENDPOINT and
            catalog["enabled"] is True and catalog.get("syncConnectionId") == cid and
            not catalog.get("syncError"), "unexpected provider")
    actions = sorted(a["id"] for a in catalog["actions"])
    validate_grants(request("/runtime-tokens"), cid)
    return cid, actions


def sync():
    cid, actions = inspect()
    expected = sorted(SERVICE + "." + a for a in CURRENT | EXTRA)
    if actions == expected:
        print("Catalog already current.")
        return
    require(actions == sorted(SERVICE + "." + a for a in CURRENT), "unexpected initial catalog")
    request(PROVIDER + "/sync", "POST", {"connectionId": cid})
    require(inspect() == (cid, expected), "verify the refreshed catalog in Open Connector")
    print("UniFi catalog verified. No runtime grants modified.")


if __name__ == "__main__":
    try:
        sync()
    except Stop as exc:
        sys.exit("Stopped: " + str(exc))
    except Exception:
        sys.exit("Unexpected failure. Verify UniFi discovery before retrying.")
