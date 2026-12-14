"""One-time, operator-reviewed Open Connector registration. Never print API responses."""
import http.client
import json
from pathlib import Path
import re
import sys

SERVICE = "wazuh_read_mcp"
ACTION = SERVICE + ".get_alerts_aggregated"
RUNTIME = "omarchy-ai-access"
CONNECTION = "omarchy-wazuh"
HEADER = "X-Open-Connector-Connection"
DISPLAY = "Wazuh audit counts"
PROVIDER = "/custom-mcp/" + SERVICE
FIELDS = ("allowedActions", "blockedActions", "allowedProxies", "allowedConnections", "allowedTriggers")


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


def matches(rules):
    return any(r in ("*", SERVICE + ".*", ACTION) for r in rules)


def preflight(tokens, connection=None):
    # This API includes OAuth backing tokens. Empty action/connection lists are unrestricted.
    target = None
    require(isinstance(tokens, list), "invalid policy response")
    for item in tokens:
        policy = {k: item[k] for k in FIELDS}
        for rules in policy.values():
            require(isinstance(rules, list) and all(isinstance(v, str) for v in rules), "invalid policy")
        allowed = policy["allowedActions"]
        ids = policy["allowedConnections"]
        blocked = matches(policy["blockedActions"])
        if item["name"] == RUNTIME:
            require(target is None and not item.get("scope") and not blocked, "ambiguous or blocked runtime")
            require(ids and allowed, "target requires explicit allowlists")
            require(re.fullmatch(r"[A-Za-z0-9_-]+", item["id"]), "unexpected token id")
            target = item["id"], policy
        else:
            accessible = not ids or connection in ids or item.get("allowConnect")
            require(blocked or (allowed and not matches(allowed)) or not accessible, "unrelated grant")
    require(target is not None, "missing runtime")
    return target


def register():
    token_id, original = preflight(request("/runtime-tokens"))
    require(all(x["service"] != SERVICE for x in request("/custom-mcp")), "provider already present")
    require(all(x["service"] != SERVICE for x in request("/connections")), "connection already present")
    spec = {"service": SERVICE, "displayName": DISPLAY, "endpoint": "http://wazuh-read-mcp:9090/mcp",
            "transport": "streamable_http", "auth": {"type": "headers", "headers": [{"name": HEADER, "prefix": ""}]}}
    request("/custom-mcp", "POST", spec)
    try:
        require(preflight(request("/runtime-tokens")) == (token_id, original), "policy changed")
        created = request("/connections/" + SERVICE, "PUT", {"authType": "custom_credential",
                          "connectionName": CONNECTION, "values": {HEADER: CONNECTION}})
        cid = created["id"]
        require(isinstance(cid, str) and cid and created["service"] == SERVICE and
                created["connectionName"] == CONNECTION, "unexpected connection")
        catalog = request(PROVIDER)
        require(all(catalog[k] == v for k, v in spec.items()) and catalog["enabled"] is True and
                catalog.get("syncConnectionId") == cid and not catalog.get("syncError") and
                [a["id"] for a in catalog["actions"]] == [ACTION], "unexpected tool discovery")
        expected = {k: list(v) for k, v in original.items()}
        if not matches(expected["allowedActions"]):
            expected["allowedActions"].append(ACTION)
        require(cid not in expected["allowedConnections"], "connection collision")
        expected["allowedConnections"].append(cid)
        require(preflight(request("/runtime-tokens"), cid) == (token_id, original), "concurrent policy change")
        request("/runtime-tokens/" + token_id, "PUT", expected)
        require(preflight(request("/runtime-tokens"), cid) == (token_id, expected), "grant verification failed")
    except Exception:
        # Preserve evidence for operator reconciliation and do not overwrite concurrent edits.
        request(PROVIDER, "PATCH", {"displayName": DISPLAY, "enabled": False})
        print("Registration incomplete. Provider disabled.", flush=True)
        raise
    print("Wazuh counts registered. Single action and connection verified.", flush=True)


if __name__ == "__main__":
    try:
        register()
    except Stop as exc:
        sys.exit("Stopped: " + str(exc))
    except Exception:
        sys.exit("Unexpected failure. Check registration and disable the provider before retrying.")
