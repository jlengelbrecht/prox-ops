"""One bounded window from Loki. Only the two Wazuh audit detections cross mTLS."""
import http.client
import json
import os
import re
import ssl
import sys
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import urlencode

SECOND = 1_000_000_000
WINDOW = 300 * SECOND
LIMIT = 1000
BUDGET = {"binding": 500, "denial": 2000}
MAX_BODY = 1024 * 1024
FEED = Path("/feed/kubernetes-audit.json")
READER = "wazuh-audit-reader"
DESTINATION = "wazuh-audit.siem.svc"
# Alloy writes compact JSON. Filter in Loki, then independently validate at both ends.
COMPLETED = '{job="kubernetes-audit"} |= `"stage":"ResponseComplete"` '
# Separate queries and budgets keep a burst of denials from consuming binding capacity.
QUERIES = {
    "binding": (COMPLETED + '|= `"resource":"clusterrolebindings"` '
                '|= `"apiGroup":"rbac.authorization.k8s.io"` |~ `"code":"2[0-9]{2}"` '
                '|~ `"verb":"(create|patch|update|delete|deletecollection)"`', 200),
    "denial": (COMPLETED + '|~ `"code":"40[13]"`', 800),
}
PATTERNS = {
    "auditID": r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}",
    "stage": "ResponseComplete",
    "actor": "[a-f0-9]{64}",
    "code": "[1-5][0-9]{2}",
    "verb": "[a-z]{1,24}",
    "namespace": "[a-z0-9-]{0,63}",
    "apiGroup": "[a-z0-9.-]{0,253}",
    "resource": "[a-z0-9.-]{0,253}",
    "subresource": "[a-z0-9.-]{0,63}",
}


def select(stamp, event, now):
    if not isinstance(stamp, str) or not re.fullmatch("[0-9]{19}", stamp):
        raise ValueError("invalid event time")
    if not now - WINDOW - 60 * SECOND <= int(stamp) <= now:
        raise ValueError("outside replay window")
    if not isinstance(event, dict) or event.keys() != PATTERNS.keys():
        raise ValueError("unexpected schema")
    if any(not isinstance(event[k], str) or not re.fullmatch(pattern, event[k])
           for k, pattern in PATTERNS.items()):
        raise ValueError("invalid audit field")
    if event["code"] in ("401", "403") or (
        event["code"].startswith("2") and event["apiGroup"] == "rbac.authorization.k8s.io"
        and event["resource"] == "clusterrolebindings"
        and event["verb"] in ("create", "patch", "update", "delete", "deletecollection")
    ):
        return {**event, "auditTimeNs": stamp}
    return None


def tls(server):
    purpose = ssl.Purpose.CLIENT_AUTH if server else ssl.Purpose.SERVER_AUTH
    context = ssl.create_default_context(purpose, cafile="/tls/ca.crt")
    context.verify_mode = ssl.CERT_REQUIRED
    context.load_cert_chain("/tls/tls.crt", "/tls/tls.key")
    return context


def category(event):
    return "denial" if event["code"] in ("401", "403") else "binding"


def deliver(kind, end):
    query, limit = QUERIES[kind]
    query = urlencode(dict(query=query, start=end - WINDOW, end=end, direction="backward", limit=limit + 1))
    loki = http.client.HTTPConnection("loki.observability.svc", 3100, timeout=10)
    try:
        loki.request("GET", "/loki/api/v1/query_range?" + query, headers={"X-Scope-OrgID": "1"})
        response = loki.getresponse()
        raw = response.read(2 * MAX_BODY + 1)
        if response.status != 200 or len(raw) > 2 * MAX_BODY:
            raise ValueError("Loki unavailable or response too large")
        result = json.loads(raw)
    finally:
        loki.close()
    if result["status"] != "success" or result["data"]["resultType"] != "streams":
        raise ValueError("audit query failed")
    records = []
    scanned = rejected = 0
    for stream in result["data"]["result"]:
        if stream["stream"].get("job") != "kubernetes-audit":
            raise ValueError("unexpected stream")
        for stamp, line in stream["values"]:
            scanned += 1
            try:
                selected = select(stamp, json.loads(line), end)
            except (TypeError, ValueError, RecursionError):
                rejected += 1
                continue
            if selected and category(selected) == kind:
                records.append(selected)
            else:
                rejected += 1
    records.sort(key=lambda r: r["auditTimeNs"])
    payload = json.dumps(records[-limit:], separators=(",", ":")).encode()
    if len(payload) > MAX_BODY:
        raise ValueError("oversized batch")
    client = http.client.HTTPSConnection(DESTINATION, 8443, timeout=10, context=tls(False))
    try:
        client.request("POST", "/audit", payload, {"Content-Type": "application/json"})
        reply = client.getresponse()
        if reply.status == 429:
            raise CapacityError
        if reply.status != 200:
            raise ValueError("receiver unavailable")
        written = int(reply.read(16))
    finally:
        client.close()
    print(f"audit {kind} scanned={scanned} matched={len(records)} written={written} rejected={rejected}", flush=True)
    if rejected or scanned > limit:
        raise ValueError("degraded coverage")


def poll():
    end = time.time_ns() - 5 * SECOND
    failure = None
    for kind in QUERIES:
        try:
            deliver(kind, end)
        except Exception as exc:
            # Always try the other class, even on query overflow or a storage error.
            print("audit delivery incomplete", kind, type(exc).__name__, flush=True)
            failure = exc
    if failure is not None:
        raise failure


def run_reader():
    while True:
        try:
            poll()
            Path("/health/delivered").touch()
        except Exception as exc:
            # Never log response text, event payloads or exception arguments.
            print("audit window incomplete", type(exc).__name__, flush=True)
        time.sleep(30)


class CapacityError(Exception):
    pass


class Journal:
    """Keep one prior generation and reconstruct deduplication after pod replacement."""
    def __init__(self, path):
        self.path = path
        self.previous = path.with_suffix(".previous")
        # Delay disk access until the first heartbeat. A storage fault should
        # fail delivery without taking the dashboard out of service.
        self.dirty = True
        self.seen = {}
        # Keep the latest source time even after the short dedup window expires.
        self.latest = {"denial": 0, "binding": 0}

    def observe(self, entries):
        for stamp, kind in entries:
            self.latest[kind] = max(self.latest[kind], stamp // SECOND)

    def publish(self, target=Path("/journal/journal.prom")):
        # A failed metric write must never turn a durable commit into a retry.
        try:
            temp = target.with_suffix(".tmp")
            temp.write_text(
                f'wazuh_audit_journal_timestamp_seconds{{signal="100101"}} {self.latest["denial"]}\n'
                f'wazuh_audit_journal_timestamp_seconds{{signal="100102"}} {self.latest["binding"]}\n'
                f'wazuh_audit_journal_success_timestamp_seconds {int(time.time())}\n'
            )
            temp.replace(target)
        except OSError:
            print("audit journal metrics unavailable", flush=True)

    def recover(self):
        seen = {}
        self.path.touch(exist_ok=True)
        for source in (self.previous, self.path):
            if source.exists():
                with source.open("r+b") as lines:
                    for line in lines:
                        if not line.endswith(b"\n"):
                            # A killed writer may leave a partial final record.
                            lines.truncate(lines.tell() - len(line))
                            break
                        event = json.loads(line)
                        seen[event["auditID"]] = (int(event["auditTimeNs"]), category(event))
                    # A prior write may have failed on fsync after complete lines.
                    os.fsync(lines.fileno())
        self.observe(seen.values())
        self.seen = seen
        self.dirty = False

    def commit(self, batch, now):
        if not isinstance(batch, list) or len(batch) > LIMIT:
            raise ValueError("invalid batch")
        if self.dirty:
            self.recover()
        self.seen = {k: t for k, t in self.seen.items() if t[0] >= now - WINDOW - 60 * SECOND}
        fresh = {}
        for record in batch:
            if not isinstance(record, dict):
                raise ValueError("invalid record")
            fields = record.copy()
            event = select(fields.pop("auditTimeNs"), fields, now)
            if event is None:
                raise ValueError("not an audit detection")
            if event["auditID"] not in self.seen:
                fresh[event["auditID"]] = event
        if not fresh:
            return 0
        remaining = BUDGET.copy()
        for _, kind in self.seen.values():
            remaining[kind] -= 1
        accepted = {}
        for key, event in fresh.items():
            kind = category(event)
            if remaining[kind] > 0:
                accepted[key] = event
                remaining[kind] -= 1
        if not accepted:
            raise CapacityError
        # Do not accept another append until we know the journal ends on a
        # complete record. Any exception leaves dirty set for recovery.
        self.dirty = True
        if self.path.exists() and self.path.stat().st_size >= 4 * MAX_BODY:
            self.path.replace(self.previous)
        payload = b"".join(json.dumps(v, separators=(",", ":")).encode() + b"\n"
                           for v in accepted.values())
        with self.path.open("ab", buffering=0) as output:
            if os.write(output.fileno(), payload) != len(payload):
                raise OSError("short journal write")
            os.fsync(output.fileno())
        durable = {k: (int(v["auditTimeNs"]), category(v)) for k, v in accepted.items()}
        self.seen.update(durable)
        self.observe(durable.values())
        self.dirty = False
        if len(accepted) < len(fresh):
            # Keep durable progress but signal incomplete coverage for retry and alerting.
            raise CapacityError
        return len(accepted)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        try:
            size = int(self.headers["Content-Length"])
            if (self.path != "/audit" or not 0 < size <= MAX_BODY or "Transfer-Encoding" in self.headers
                    or self.headers.get_content_type() != "application/json"):
                raise ValueError("invalid request")
            data = self.rfile.read(size)
            if len(data) != size:
                raise ValueError("incomplete request")
            count = self.server.journal.commit(json.loads(data), time.time_ns())
        except CapacityError:
            self.send_error(429)
            return
        except (TypeError, KeyError, ValueError, RecursionError):
            self.send_error(400)
            return
        self.server.journal.publish()
        self.send_response(200)
        self.end_headers()
        self.wfile.write(str(count).encode())


class Receiver(HTTPServer):
    # Never block the accept loop indefinitely on a partial TLS handshake.
    def get_request(self):
        conn, addr = super().get_request()
        conn.settimeout(5)
        try:
            secured = self.context.wrap_socket(conn, server_side=True)
            if secured.getpeercert()["subject"] != ((("commonName", READER),),):
                secured.close()
                raise ssl.SSLError("unexpected client")
            return secured, addr
        except Exception:
            conn.close()
            raise

    def handle_error(self, *args):
        print("audit receiver failed", flush=True)


if __name__ == "__main__":
    if sys.argv[1:] == ["read"]:
        run_reader()
    elif sys.argv[1:] == ["receive"]:
        os.umask(0o027)
        with Receiver(("0.0.0.0", 8443), Handler) as server:
            server.context = tls(True)
            server.journal = Journal(FEED)
            server.serve_forever()
    else:
        sys.exit(2)
