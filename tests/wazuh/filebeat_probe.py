"""Capture actual Filebeat bulk metadata on loopback in the networkless manager."""
import json
import re
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

bulk = []
created = set()


class Indexer(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, body):
        data = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self.reply({"version": {"number": "7.10.2"}})

    def do_PUT(self):
        self.reply({"acknowledged": True})

    def do_POST(self):
        assert self.path.split("?")[0] == "/_bulk"
        lines = self.rfile.read(int(self.headers["Content-Length"])).splitlines()
        items = []
        for i in range(0, len(lines), 2):
            meta = json.loads(lines[i])["create"]
            assert meta["pipeline"].endswith("-wazuh-alerts-pipeline")
            event = json.loads(lines[i + 1])
            bulk.append((event["message"], meta.get("_id")))
            key = meta.get("_id")
            if key in created:
                items.append({"create": {"status": 409, "error": {
                    "type": "version_conflict_engine_exception", "reason": "already exists"}}})
            else:
                created.add(key)
                items.append({"create": {"status": 201}})
        self.reply({"errors": any("error" in i["create"] for i in items), "items": items})


with HTTPServer(("127.0.0.1", 0), Indexer) as server:
    threading.Thread(target=server.serve_forever, daemon=True).start()
    first = {"timestamp": "2026-12-17T01:23:45.678+0000", "rule": {"id": "100102"}, "id": "1.001"}
    messages = [json.dumps(first), json.dumps(dict(first, id="1.002")),
                json.dumps(dict(first, rule={"id": "100211"}))]
    path = Path("/var/ossec/logs/alerts/alerts.json")
    path.parent.mkdir(exist_ok=True)
    for attempt in range(3):
        # Replay at new offsets with a fresh registry. Reuse that registry on
        # the last start to verify conflicts were acknowledged and bookmarked.
        batch = messages if not attempt else messages[::-1]
        if attempt < 2:
            path.write_text("\n".join(batch) + "\n")
        subprocess.run(["filebeat", "-e", "-once", "-E", "logging.level=warning",
                        "--path.data", f"/tmp/registry-{min(attempt, 1)}",
                        "-E", "setup.template.enabled=false",
                        "-E", "output.elasticsearch.compression_level=0",
                        "-E", f'output.elasticsearch.hosts=["http://127.0.0.1:{server.server_port}"]',
                        "-M", "wazuh.alerts.input.close_eof=true"],
                       check=True, timeout=35)
    server.shutdown()

assert len(bulk) == 2 * len(messages), len(bulk)
ids = {}
for message, key in bulk:
    assert message in messages and re.fullmatch("[0-9a-f]{64}", key or "")
    ids.setdefault(message, []).append(key)
assert len(ids) == len(messages)
assert all(len(keys) == 2 and keys[0] == keys[1] for keys in ids.values())
assert len({keys[0] for keys in ids.values()}) == len(messages)
