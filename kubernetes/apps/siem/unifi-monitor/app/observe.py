"""Expose timestamps of forwarded syslog flows, independently of Wazuh rules."""
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import re
import subprocess
import threading
import time

SENDERS = {
    "10.20.66.1": "udm-se", "10.20.64.3": "unvr-pro", "10.20.66.109": "unas-pro-8",
    "10.20.65.5": "u7-pro-max", "10.20.65.42": "usp-rps", "10.20.65.47": "u6-iw-a",
    "10.20.65.117": "usp-pdu-pro", "10.20.65.156": "usw-ultra", "10.20.65.159": "ac-pro",
    "10.20.65.167": "usw-pro-24-poe", "10.20.65.176": "e7", "10.20.65.186": "u6-iw-b",
    "10.20.65.198": "usw-aggregation", "10.20.65.212": "usw-pro-48-poe",
    "10.20.65.226": "usw-pro-aggregation",
}
FILTER = {"source_ip": list(SENDERS), "destination_pod": ["siem/wazuh-core-0"],
          "destination_port": ["5514"], "protocol": ["UDP"], "verdict": ["FORWARDED"]}
SERVER = "hubble-relay.kube-system.svc.cluster.local:80"
COMMAND = ["/tools/hubble", "observe", "--server", SERVER,
           "--since", "45s", "--allowlist", json.dumps(FILTER), "--output", "jsonpb",
           "--field-mask", "time,IP.source,destination.namespace,destination.pod_name,l4.UDP.destination_port,verdict"]
seen = dict.fromkeys(SENDERS, 0)
last_success = 0
peers = frozenset()


def connected_nodes(records):
    # Hubble CLI JSON serializes the NodeState enum as text.
    names = set()
    for item in records:
        if item.get("state") != "NODE_CONNECTED":
            continue
        name = item["name"].rsplit("/", 1)[-1]
        if re.fullmatch(r"[a-z0-9][a-z0-9.-]{0,252}", name):
            names.add(name)
    return frozenset(names)


def update(record, now):
    flow = record.get("flow")
    if flow is None:
        return
    destination = flow["destination"]
    ip = flow["IP"]["source"]
    if (ip not in SENDERS or destination.get("namespace") != "siem"
            or destination.get("pod_name") != "wazuh-core-0" or flow.get("verdict") != "FORWARDED"
            or flow.get("l4", {}).get("UDP", {}).get("destination_port") != 5514):
        return
    stamp = datetime.fromisoformat(flow["time"])
    if stamp.tzinfo is None or stamp.timestamp() > now + 5:
        raise ValueError("invalid source timestamp")
    seen[ip] = max(seen[ip], int(stamp.timestamp()))


def scan():
    # Bound the CLI lifetime and process its output line by line. An empty
    # successful query advances scan health but never a sender's timestamp.
    global last_success, peers
    # The CLI sends per-peer query errors to stderr even on a zero exit.
    # JSON status records and flow records are both consumed in memory.
    failed = set()
    with subprocess.Popen(COMMAND, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT) as child:
        timer = threading.Timer(20, child.kill)
        timer.start()
        try:
            for line in child.stdout:
                record = json.loads(line)
                if "flow" in record:
                    update(record, time.time())
                elif "node_status" in record:
                    status = record["node_status"]
                    if status.get("state_change") != "NODE_CONNECTED":
                        names = status.get("node_names")
                        if not isinstance(names, list) or not names:
                            return
                        failed.update(name.rsplit("/", 1)[-1] for name in names)
                else:
                    # An unclassified or lost-event record cannot establish visibility.
                    return
            if child.wait() != 0:
                return
        finally:
            timer.cancel()
            if child.poll() is None:
                child.kill()
    # Successful empty scans are meaningful only when the Wazuh node is
    # connected. Prometheus joins this snapshot with kube_pod_info.
    result = subprocess.run(["/tools/hubble", "list", "nodes", "--server", SERVER, "-o", "json"],
                            timeout=12, check=True, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    peers = connected_nodes(json.loads(result.stdout)) - failed
    last_success = int(time.time())


def observe():
    while True:
        try:
            scan()
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, AttributeError, OverflowError):
            # Neither CLI errors nor flow records belong in container logs.
            pass
        time.sleep(10)


def metrics():
    lines = [f"unifi_syslog_observer_last_success_seconds {last_success}"]
    for name in sorted(peers):
        lines.append(f'unifi_syslog_relay_connected{{relay_node="{name}"}} 1')
    for ip, model in SENDERS.items():
        lines.append(f'unifi_syslog_last_forwarded_seconds{{device="{model}"}} {seen[ip]}')
    return ("\n".join(lines) + "\n").encode()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path != "/metrics":
            self.send_error(404)
            return
        data = metrics()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


if __name__ == "__main__":
    threading.Thread(target=observe, daemon=True).start()
    HTTPServer(("0.0.0.0", 9109), Handler).serve_forever()
