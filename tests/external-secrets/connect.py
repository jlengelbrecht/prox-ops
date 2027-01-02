"""Stand-in for 1Password Connect, and for the few other servers that stores and generators ask."""
import json, re, threading, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

VAULTS = json.load(open("/src/vaults.json"))  # [{"id": ..., "name": ..., "items": [...]}]
TEXT = "made-up"
LAG = 0.3  # seconds until a read shows what was written: the real one answers from a copy
LATEST = {}  # item ID -> the item as 1Password has it
METADATA = ('<E entityID="https://authentik.homelab0.org/application/saml/wazuh-sso/metadata/">'
            "<X509Certificate/><SingleSignOnService/></E>")


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def reply(self, body, code=200):
        body = body.encode() if isinstance(body, str) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def handle_any(self):
        url = urlparse(self.path)
        sent = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if url.path == "/metadata":
            return self.reply(METADATA)
        if url.path == "/token":
            return self.reply({"id_token": TEXT, "access_token": TEXT})
        if url.path.startswith("/v1/auth/"):
            return self.reply({"auth": {"client_token": "t", "lease_duration": 600, "policies": ["p"]}})
        if url.path.startswith("/v1/database/"):
            return self.reply({"data": {"username": TEXT, "password": TEXT}})
        if url.path == "/items":  # not in the real one: what the test wants to know
            return self.reply({item["title"]: {field["label"]: field.get("value") for field in item.get("fields", []) if field.get("purpose") != "NOTES"}
                               for vault in VAULTS for item in vault["items"]})
        if self.headers.get("Authorization") != "Bearer token":
            return self.reply({"status": 401, "message": "wrong token"}, 401)

        wanted = re.search(r'"(.*)"', parse_qs(url.query).get("filter", [""])[0])
        path = url.path.strip("/").split("/")[2:]  # without v1/vaults
        if not path:
            return self.reply([{"id": vault["id"], "name": vault["name"]} for vault in VAULTS if not wanted or wanted[1] == vault["name"]])
        vault = next((vault for vault in VAULTS if vault["id"] == path[0]), None)
        if vault is None:
            return self.reply({"status": 404, "message": "no such vault"}, 404)
        items = vault["items"]
        if len(path) < 3 and self.command == "POST":
            item = json.loads(sent) | {"id": uuid.uuid4().hex[:26], "version": 1, "vault": {"id": vault["id"]}}
            # The real one adds an empty section (external-secrets#5927) and a field for notes.
            item["sections"] = item.get("sections") or [{"id": "", "label": ""}]
            item["fields"].append({"id": "notesPlain", "type": "STRING", "purpose": "NOTES", "label": "notesPlain"})
            LATEST[item["id"]] = item
            threading.Timer(LAG, items.append, [item]).start()
            return self.reply(item)
        if len(path) < 3:
            return self.reply([item for item in items if not wanted or wanted[1] == item["title"]])
        item = next((item for item in items if item["id"] == path[2]), None)
        if item is None:
            return self.reply({"status": 404, "message": "no such item"}, 404)
        if self.command == "DELETE":
            threading.Timer(LAG, items.remove, [item]).start()
            return self.reply("", 204)
        if self.command == "PUT":
            new, latest = json.loads(sent), LATEST.get(item["id"], item)
            # The real one refuses a change to a version that is not the latest, also when nothing changes.
            if new.get("version") != latest["version"]:
                return self.reply({"status": 400, "message": f"Unable to update item {item['title']!r}"}, 400)
            new = LATEST[item["id"]] = new | {"version": new["version"] + 1}
            threading.Timer(LAG, lambda: items.__setitem__(items.index(item), new)).start()
            return self.reply(new)
        return self.reply(item)

    do_GET = do_POST = do_PUT = do_DELETE = handle_any


ThreadingHTTPServer(("", 8080), Handler).serve_forever()
