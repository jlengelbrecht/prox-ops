"""Bounded Tetragon policy replay from Alloy's Loki streams to the local Wazuh journal."""
import calendar
import datetime
import http.client
import json
import os
import re
import ssl
import sys
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urlencode

SECOND = 10**9
WINDOW = 300 * SECOND
GRACE = 60 * SECOND
SEND_TIMEOUT = 8
LIMIT = 32
ROW = 512
JOURNAL_LIMIT = 3 * 1024 * 1024
CLIENT = "wazuh-krt-reader.siem.svc"
SERVER = "wazuh-krt.siem.svc"


class Contract(NamedTuple):
    namespace: str
    event: str
    exported: str
    action: str


# Tetragon 1.8 reports the same action in monitor mode. Never infer syscall outcome.
POST = Contract("media", "process_kprobe", "KPROBE_ACTION_POST", "post")
SOCKET = Contract("media", "process_kprobe", "KPROBE_ACTION_OVERRIDE", "override")
EXEC = Contract("media", "process_tracepoint", "KPROBE_ACTION_NOTIFYENFORCER", "notify_enforcer")
POLICIES = {
    "detect-cryptominers": POST,
    "fileflows-privilege-monitor": POST,
    "krt-sentinel": POST._replace(namespace="siem"),
    "sonarr-runtime-socket": SOCKET,
    "media-runtime-socket": SOCKET,
    "sonarr-xmrig": EXEC,
    "media-xmrig": EXEC,
}
SOURCE = {"namespace": "kube-system", "app": "tetragon", "container": "export-stdout"}
SELECTOR = '{namespace="kube-system",app="tetragon",container="export-stdout"}'
FIELDS = {"policy", "action", "workload", "namespace", "node", "event_time"}


def unique(pairs):
    obj = dict(pairs)
    if len(pairs) != len(obj):
        raise ValueError
    return obj


def timestamp(value):
    match = re.fullmatch(r"([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2})(?:[.]([0-9]{1,9}))?Z", value)
    if not match:
        raise ValueError
    base, fraction = match.groups()
    seconds = calendar.timegm(datetime.datetime.fromisoformat(base).timetuple())
    digits = (fraction or "").ljust(9, "0")
    return f"{base}.{digits}Z", seconds * SECOND + int(digits)


def canonical(record, now):
    if not isinstance(record, dict) or record.keys() != {"krt"}:
        raise ValueError
    e = record["krt"]
    if not isinstance(e, dict) or e.keys() != FIELDS or not all(type(v) is str for v in e.values()):
        raise ValueError
    contract = POLICIES.get(e["policy"])
    if not contract or contract.namespace != e["namespace"] or contract.action != e["action"]:
        raise ValueError
    if (e["policy"].startswith("sonarr-") and e["workload"] != "sonarr"
            or e["policy"].startswith("media-") and e["workload"] == "sonarr"):
        raise ValueError
    if e["policy"] == "krt-sentinel" and e["workload"] != "sentinel-index":
        raise ValueError
    for key, limit in (("workload", 253), ("node", 63)):
        if len(e[key]) > limit or not all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", part)
                                          for part in e[key].split(".")):
            raise ValueError
    stamp, ns = timestamp(e["event_time"])
    if stamp != e["event_time"] or not now - WINDOW - GRACE <= ns <= now:
        raise ValueError
    line = json.dumps(record, sort_keys=True, separators=(",", ":")).encode()
    if len(line) > ROW:
        raise ValueError
    return line, ns


def project(labels, line, policy, end):
    if any(labels.get(k) != v for k, v in SOURCE.items()) or not re.fullmatch(
            r"tetragon-[a-z0-9]{5}", labels["pod"]):
        raise ValueError
    event = json.loads(line, object_pairs_hook=unique)
    contract = POLICIES[policy]
    if not isinstance(event, dict) or {key for key in event if key.startswith("process_")} != {contract.event}:
        raise ValueError
    probe = event[contract.event]
    pod = probe["process"]["pod"]
    if (event["node_name"] != labels["node_name"] or probe["policy_name"] != policy
            or probe["action"] != contract.exported):
        raise ValueError
    record = {"krt": dict(policy=policy, action=contract.action, node=event["node_name"],
                          workload=pod["workload"], namespace=pod["namespace"],
                          event_time=timestamp(event["time"])[0])}
    return canonical(record, end)


def context(server):
    purpose = ssl.Purpose.CLIENT_AUTH if server else ssl.Purpose.SERVER_AUTH
    tls = ssl.create_default_context(purpose, cafile="/tls/ca.crt")
    tls.verify_mode = ssl.CERT_REQUIRED
    tls.load_cert_chain("/tls/tls.crt", "/tls/tls.key")
    return tls


def query(policy, end):
    # Filter the masked sidecar in Loki. Never interpolate values from events.
    expression = SELECTOR + ' |= "' + POLICIES[policy].event + '" |= "' + policy + '"'
    expression += r' |~ `"policy_name"\s*:\s*"' + policy + '"`'
    params = urlencode(dict(query=expression, limit=LIMIT + 1, direction="forward",
                             start=end - WINDOW, end=end))
    conn = http.client.HTTPConnection("loki.observability.svc", 3100, timeout=10)
    try:
        conn.request("GET", "/loki/api/v1/query_range?" + params, headers={"X-Scope-OrgID": "1"})
        response = conn.getresponse()
        body = response.read(1024 * 1024 + 1)
        if response.status != 200 or len(body) > 1024 * 1024:
            raise ValueError
        data = json.loads(body, object_pairs_hook=unique)
        if data["status"] != "success" or data["data"]["resultType"] != "streams" or data.get("warnings"):
            raise ValueError
        return data["data"]["result"]
    finally:
        conn.close()


def send(lines):
    client = http.client.HTTPSConnection(SERVER, 8446, timeout=SEND_TIMEOUT, context=context(False))
    try:
        client.request("POST", "/krt", b"[" + b",".join(lines) + b"]", {"Content-Type": "application/json"})
        reply = client.getresponse()
        if reply.status != 200:
            raise ValueError
        return int(reply.read(16))
    finally:
        client.close()


def poll(canary=False, *, clock=time.time_ns):
    complete = True
    for policy in POLICIES:
        if policy == "krt-sentinel" and not canary:
            continue
        try:
            # Each policy gets the full replay window even after earlier slow requests.
            end = clock() - 5 * SECOND
            lines = []
            scanned = rejected = 0
            for stream in query(policy, end):
                for stamp, line in stream["values"]:
                    scanned += 1
                    try:
                        if not end - WINDOW <= int(stamp) <= end:
                            raise ValueError
                        lines.append(project(stream["stream"], line, policy, end))
                    except (ValueError, KeyError, TypeError, RecursionError):
                        rejected += 1
            # The embedded event can predate Loki ingestion. Reserve the send
            # timeout and isolate expiring rows so they cannot poison a batch.
            cutoff = clock() + SEND_TIMEOUT * SECOND - WINDOW - GRACE
            fresh = [line for line, stamp in lines if stamp >= cutoff]
            rejected += len(lines) - len(fresh)
            written = send(fresh[:LIMIT])
            print(f"{policy} scanned={scanned} rejected={rejected} written={written}", flush=True)
            if rejected or scanned > LIMIT:
                complete = False
        except Exception as exc:
            print("incomplete window", policy, type(exc).__name__, flush=True)
            complete = False
    return complete


class Busy(Exception):
    pass


class Journal:
    """Single writer. The canonical line is the identity across overlapping reads."""
    def __init__(self, path):
        self.path = path
        self.seen = None

    def publish(self, target=Path("/krt-signals/krt.prom")):
        # Retain only recent source times for the independent loss check.
        metrics = [f"wazuh_krt_journal_bytes {self.path.stat().st_size}\n"]
        for policy in POLICIES:
            last = max((ns for ns, name in self.seen.values() if name == policy), default=0)
            metrics.append(f'wazuh_krt_journal_timestamp_seconds{{signal="{policy}"}} {last // SECOND}\n')
        tmp = target.with_suffix(".tmp")
        tmp.write_text("".join(metrics))
        tmp.chmod(0o644)
        tmp.replace(target)

    def sync_directory(self):
        fd = os.open(self.path.parent, os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def recover(self):
        seen = {}
        self.path.touch(exist_ok=True)
        with self.path.open("r+b") as f:
            for line in f:
                if not line.endswith(b"\n"):
                    f.truncate(f.tell() - len(line))
                    break
                event = json.loads(line, object_pairs_hook=unique)["krt"]
                seen[line[:-1]] = (timestamp(event["event_time"])[1], event["policy"])
            os.fsync(f.fileno())
        self.sync_directory()
        self.seen = seen

    def commit(self, batch, now):
        if not isinstance(batch, list) or len(batch) > LIMIT:
            raise ValueError
        entries = {}
        for record in batch:
            line, ns = canonical(record, now)
            entries[line] = (ns, record["krt"]["policy"])
        if self.seen is None:
            self.recover()
        self.seen = {k: v for k, v in self.seen.items() if v[0] >= now - 900 * SECOND}
        new = {k: v for k, v in entries.items() if k not in self.seen}
        if not new:
            return 0
        seen = self.seen | new
        if any(sum(p == policy and t >= now - WINDOW - GRACE for t, p in seen.values()) > 2 * LIMIT for policy in POLICIES):
            raise Busy
        # Never rename an input that the manager may still be tailing.
        # Leave every acknowledged record in place and signal backpressure.
        payload = b"".join(line + b"\n" for line in new)
        if self.path.stat().st_size + len(payload) > JOURNAL_LIMIT:
            raise Busy
        # On any I/O failure reconstruct the durable prefix before accepting more.
        self.seen = None
        with self.path.open("ab", buffering=0) as out:
            if os.write(out.fileno(), payload) != len(payload):
                raise OSError
            os.fsync(out.fileno())
        self.sync_directory()
        self.seen = seen
        return len(new)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        try:
            size = int(self.headers["Content-Length"])
            if (self.path != "/krt" or self.headers.get_content_type() != "application/json"
                    or "Transfer-Encoding" in self.headers or len(self.headers.get_all("Content-Length")) != 1
                    or not 0 < size <= (ROW + 1) * LIMIT + 1):
                raise ValueError
            data = self.rfile.read(size)
            if len(data) != size:
                raise ValueError
            count = self.server.journal.commit(json.loads(data, object_pairs_hook=unique), time.time_ns())
            self.server.journal.publish()
        except Busy:
            self.send_error(429)
            return
        except (KeyError, TypeError, ValueError, RecursionError):
            self.send_error(400)
            return
        self.send_response(200)
        self.end_headers()
        self.wfile.write(str(count).encode())


class Receiver(HTTPServer):
    def get_request(self):
        conn, addr = super().get_request()
        conn.settimeout(5)
        try:
            secured = self.tls.wrap_socket(conn, server_side=True)
            if secured.getpeercert().get("subjectAltName") != (("DNS", CLIENT),):
                secured.close()
                raise ssl.SSLError
            return secured, addr
        except Exception:
            conn.close()
            raise

    def handle_error(self, *args):
        print("KRT receiver unavailable", flush=True)


if __name__ == "__main__":
    if sys.argv[1:] in (["read"], ["read", "--canary"]):
        while True:
            if poll("--canary" in sys.argv):
                Path("/health/delivered").touch()
            time.sleep(30)
    elif sys.argv[1:] == ["receive"]:
        os.umask(0o027)
        with Receiver(("0.0.0.0", 8446), Handler) as server:
            server.tls = context(True)
            server.journal = Journal(Path("/krt/events.json"))
            server.serve_forever()
    else:
        sys.exit(2)
