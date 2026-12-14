"""Private indexer adapter for GenSecAI. Only the requested time window is input."""
import base64
import http.client
import json
import ssl
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import BoundedSemaphore

RULES = ("100101", "100102")
WINDOWS = ("now-5m", "now-15m", "now-30m", "now-1h", "now-6h", "now-12h", "now-24h")


def query(body):
    # Never forward client query DSL, indices, headers, or aggregations.
    period = body["query"]["bool"]["must"][0]["range"]["timestamp"]
    if (body.get("size") != 0 or period["gte"] not in WINDOWS or period.get("lte") != "now"
            or body["aggs"]["by_rule"]["terms"]["size"] < 2):
        raise ValueError
    return {
        "size": 0, "track_total_hits": True, "timeout": "4s",
        "query": {"bool": {"filter": [
            {"range": {"timestamp": {"gte": period["gte"], "lte": "now"}}},
            {"terms": {"rule.id": list(RULES)}},
        ]}},
        "aggs": {"by_rule": {"terms": {"field": "rule.id", "size": 2}}},
    }


def counts(source):
    # A failed shard, missing index or partial result must never look like zero alerts.
    shards = source["_shards"]
    if (source["timed_out"] is not False or shards["failed"] or not shards["total"]
            or shards["successful"] != shards["total"]):
        raise ValueError
    total = source["hits"]["total"]
    if isinstance(total, dict):
        if total["relation"] != "eq":
            raise ValueError
        total = total["value"]
    result = {}
    for entry in source["aggregations"]["by_rule"]["buckets"]:
        key, n = entry["key"], entry["doc_count"]
        if key not in RULES or key in result or type(n) is not int or n < 0:
            raise ValueError
        result[key] = n
    if type(total) is not int or sum(result.values()) != total:
        raise ValueError
    return {"hits": {"total": {"value": total, "relation": "eq"}},
            "aggregations": {"by_rule": {"buckets": [
                {"key": key, "doc_count": n} for key, n in result.items()]}}}


def search(request):
    token = base64.b64encode(b"mcp_audit_counts:" + Path("/run/counts/password").read_bytes()).decode()
    client = http.client.HTTPSConnection("127.0.0.1", 9200, timeout=6,
                                         context=ssl.create_default_context(cafile="/tls/ca.crt"))
    try:
        client.request("POST", "/wazuh-alerts-4.x-*/_search?allow_no_indices=false&allow_partial_search_results=false",
                       json.dumps(request), {"Content-Type": "application/json", "Authorization": "Basic " + token})
        response = client.getresponse()
        if response.status != 200:
            raise ValueError
        return counts(json.loads(response.read(65536)))
    finally:
        client.close()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        try:
            size = int(self.headers["Content-Length"])
            if (not 0 < size <= 8192 or "Transfer-Encoding" in self.headers
                    or self.path != "/wazuh-alerts-*/_search"):
                raise ValueError
            request = query(json.loads(self.rfile.read(size)))
        except (TypeError, ValueError, KeyError, IndexError, RecursionError, AttributeError):
            self.send_error(400)
            return
        try:
            data = json.dumps(search(request)).encode()
        except Exception:
            print("Wazuh count query unavailable", flush=True)
            self.send_error(503)
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class Server(ThreadingHTTPServer):
    # Bound simultaneous handshakes and searches inside the small sidecar.
    slots = BoundedSemaphore(8)

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def finish_request(self, request, client_address):
        # Wrap and authenticate only in the worker, never in the accept loop.
        request.settimeout(5)
        with self.context.wrap_socket(request, server_side=True) as client:
            if client.getpeercert()["subject"] != ((("commonName", "wazuh-read-mcp"),),):
                raise ssl.SSLError("unexpected identity")
            super().finish_request(client, client_address)

    def handle_error(self, *args):
        print("Wazuh count request failed", flush=True)


if __name__ == "__main__":
    with Server(("0.0.0.0", 9443), Handler) as server:
        server.context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH, cafile="/tls/ca.crt")
        server.context.verify_mode = ssl.CERT_REQUIRED
        server.context.load_cert_chain("/tls/tls.crt", "/tls/tls.key")
        server.serve_forever()
