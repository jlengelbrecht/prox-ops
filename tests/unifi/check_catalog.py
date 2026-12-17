"""Check the rendered UniFi MCP image offline with Podman, Kustomize and PyYAML."""
import json
from pathlib import Path
import subprocess
import sys

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "kubernetes/apps/mcp/open-flow-approval/app"))
import privileged_mcp as relay  # noqa: E402

READS = {
    "unifi_list_devices", "unifi_get_device_details", "unifi_list_clients", "unifi_list_networks",
    "unifi_list_firewall_zones", "unifi_list_firewall_policies", "unifi_get_firewall_policy_order",
    "unifi_list_firewall_groups", "unifi_list_routes", "unifi_list_active_routes",
    "unifi_list_traffic_routes", "unifi_list_events", "unifi_get_traffic_flows",
}


def check():
    app = ROOT / "kubernetes/apps/mcp/mcp-servers/app"
    docs = list(yaml.safe_load_all(subprocess.check_output(["kustomize", "build", app])))
    service, = [d for d in docs if d["kind"] == "Service" and d["metadata"]["name"] == "unifi-mcp"]
    if (service["spec"]["selector"] != {"app.kubernetes.io/name": "open-flow-approval"} or
            [p["targetPort"] for p in service["spec"]["ports"]] != ["gated-unifi"]):
        raise ValueError("UniFi must use the connection approval relay")
    deployment, = [d for d in docs if d["kind"] == "Deployment" and d["metadata"]["name"] == "unifi-mcp"]
    container, = deployment["spec"]["template"]["spec"]["containers"]
    env = {v["name"]: v["value"] for v in container["env"]}
    image, digest = container["image"].split("@sha256:")
    cmd = ["podman", "run", "--rm", "--timeout=45", "--network=none", "--cap-drop=ALL",
           "--security-opt=no-new-privileges", "-i", "-e", "UNIFI_HOST=127.0.0.1",
           "-e", "UNIFI_USERNAME=fixture", "-e", "UNIFI_PASSWORD=fixture"]
    for key in ("UNIFI_ENABLED_TOOLS", "UNIFI_TOOL_REGISTRATION_MODE", "UNIFI_META_TOOLS_ENABLED"):
        cmd.extend(["-e", key + "=" + env[key]])
    cmd.append(image.rsplit(":", 1)[0] + "@sha256:" + digest)
    with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as proc:
        def send(method, params, ident=None):
            req = {"jsonrpc": "2.0", "method": method, "params": params}
            if ident is not None:
                req["id"] = ident
            print(json.dumps(req), file=proc.stdin, flush=True)
            if ident is not None:
                return json.loads(proc.stdout.readline())["result"]

        send("initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
                            "clientInfo": {"name": "offline", "version": "1"}}, 1)
        send("notifications/initialized", {})
        result = send("tools/list", {}, 2)
        proc.stdin.close()
        if proc.wait(timeout=10):
            raise RuntimeError("UniFi MCP exited unsuccessfully")
    gated = json.loads(relay.tool_list(json.dumps({"result": result})))["result"]
    names = [tool["name"] for tool in gated["tools"]]
    if sorted(names) != sorted(READS | {relay.STATUS_TOOL}) or gated.get("nextCursor"):
        raise ValueError(f"Unexpected UniFi catalog {names}")
    for tool in gated["tools"]:
        if (tool.get("annotations", {}).get("readOnlyHint") is not True or
                relay.RECEIPT_FIELD not in tool["inputSchema"]["properties"]):
            raise ValueError(f"Unexpected tool schema for {tool['name']}")
    print(f"Verified {len(READS)} read-only UniFi tools plus approval status")


if __name__ == "__main__":
    check()
