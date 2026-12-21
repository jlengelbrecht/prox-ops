"""Exercise the two Nginx configs against fake Authentik and CoPilot in a networkless pod."""
import os
from pathlib import Path
import subprocess
import tempfile

import yaml

from smoke import APP, podman, start

# Disposable test interpreter only. Both HTTP servers below are loopback-only.
PYTHON = "docker.io/library/python@sha256:2fe5997d249a808b8eeea52c58a1dbffbba28754dc11699ef5c029f2d818ce79"
CHECK = r'''
import http.client
import http.server
import json
import socket
import threading

assert {name for _, name in socket.if_nameindex()} == {"lo"}
host = "copilot.homelab0.org"
requests = []


class Fake(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        auth = self.server.server_port == 9000
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        requests.append((auth, self.path, self.headers, body))
        cookie = self.headers.get("Cookie")
        code = 200
        if auth and self.path.endswith("/auth/nginx"):
            code = {"session=ok": 200, "session=no": 403, "session=error": 500}.get(cookie, 401)
        if not auth and self.path.endswith("unauthorized"):
            code = 401
        self.send_response(code)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(b"<head>synthetic</head>")

    do_POST = do_GET


for port in [9000, 5000]:
    server = http.server.HTTPServer(("127.0.0.1", port), Fake)
    threading.Thread(target=server.serve_forever, daemon=True).start()


def call(path, cookie="", origin="https://" + host, name=host, port=18081, data=None):
    requests.clear()
    client = http.client.HTTPConnection("127.0.0.1", port, timeout=4)
    client.request("POST" if data else "GET", path, body=data, headers={
        "Cookie": cookie, "Host": name, "Origin": origin, "Authorization": "Bearer example",
        "X-Authentik-Username": "forged", "Content-Type": "application/json"})
    reply = client.getresponse()
    reply.payload = reply.read()
    client.close()
    for auth, _, headers, body in requests:
        assert not headers.get("X-Authentik-Username")
        if auth:
            assert not headers.get("Authorization") and not body
        else:
            assert not headers.get("Cookie")
    return reply


callback = "/api/auth/sso/azure/callback?code=synthetic&state=example"
for path in ["/", "/copilot-icons.js", "/api/auth/login", "/api/alerts", "/api/auth/sso/azure/login", callback, "/sso-callback"]:
    reply = call(path)
    assert reply.status == 302 and reply.getheader("Location").startswith("/outpost.goauthentik.io/start")
    assert len(requests) == 1 and requests[0][0]
script = b'<script src="/copilot-icons.js"></script>'
for path in ["/", "/users"]:
    page = call(path, "session=ok")
    assert page.status == 200 and page.payload.count(script) == 1
    assert page.payload.index(script) < page.payload.index(b'type="module"')
    assert "connect-src 'self';" in page.getheader("Content-Security-Policy")
assert call("/copilot-icons.js", "session=no").status == 403
icons = call("/copilot-icons.js", "session=ok")
assert icons.status == 200 and icons.getheader("Content-Type") == "application/javascript"
assert len(requests) == 1 and requests[0][0]
assert b"*/\nwindow.IconifyPreload = " in icons.payload
sets = json.loads(icons.payload.split(b"window.IconifyPreload = ", 1)[1].strip()[:-1])
assert any(s["prefix"] == "carbon" and s["icons"]["trash-can"]["body"] for s in sets)
reply = call(callback, "session=ok", origin="")
assert reply.status == 200 and reply.payload == b"<head>synthetic</head>"
check, backend = requests
assert check[0] and "?" not in check[1]
assert check[2]["X-Original-URL"] == "https://" + host + "/"
assert not backend[0] and backend[1] == callback
assert call(callback, "session=no").status == 403
assert call("/api/", "session=no").status == 403
assert call("/api/", "session=error").status == 500
assert call("/api/", name="wrong.invalid").status == 403
assert call("/outpost.goauthentik.io/callback?code=example").status == 200
assert len(requests) == 1 and requests[0][0] and requests[0][1].endswith("/callback?code=example")
assert call("/api/", "session=ok", origin="https://wrong.invalid").status == 403
assert call("/api/", "session=ok", name="127.0.0.1:18080", port=8081).status == 403
assert call("/api/unauthorized", "session=ok").status == 401
assert call("/api/test", "session=ok", data=b"{}").status == 200
assert [r[0] for r in requests] == [True, False]
assert requests[1][2]["Authorization"] == "Bearer example"
assert requests[1][2]["X-Forwarded-Proto"] == "https"
assert requests[1][3] == b"{}"
print("PASS: gated offline icon preload, redirects, callback, denied user, outpost failure, host/origin, credential separation and API")
'''


def main():
    if os.geteuid() == 0:
        raise SystemExit("Run with rootless Podman")
    access = APP.parent / "access"
    deployment = yaml.safe_load((access / "deployment.yaml").read_text())
    spec = deployment["spec"]["template"]["spec"]
    proxy = spec["containers"][0]
    proxy["securityContext"]["runAsUser"] = spec["securityContext"]["runAsUser"]
    app = yaml.safe_load((APP / "statefulset.yaml").read_text())
    frontend, = (c for c in app["spec"]["template"]["spec"]["containers"] if c["name"] == "frontend")
    configs = [(access / "nginx.conf").read_text()
               .replace("listen 8080", "listen 18081")
               .replace("authentik-server.security.svc.cluster.local:80", "127.0.0.1:9000")
               .replace("copilot-web.soc-pilot.svc.cluster.local", "127.0.0.1"),
               (APP / "nginx.conf").read_text()]
    with tempfile.TemporaryDirectory() as tmp:
        pod = podman("pod", "create", "--network=none", "--share=net")
        try:
            for i, config in enumerate(configs):
                path = Path(tmp) / str(i)
                path.mkdir()
                path.chmod(0o755)
                (path / "nginx.conf").write_text(config)
                (path / "nginx.conf").chmod(0o644)
                if i == 0:
                    for name in ("copilot-icons.js", "console.conf"):
                        (path / name).write_bytes((access / name).read_bytes())
                        (path / name).chmod(0o644)
                cid = start(pod, path, (proxy, frontend)[i], {})
                if podman("inspect", "--format", "{{.State.Running}}", cid) != "true":
                    raise SystemExit(podman("logs", cid, stderr=subprocess.STDOUT))
            print(podman("run", "--pull=never", "--rm", "--pod", pod, "--read-only",
                         "--cap-drop=all", "--user=101:101", "-i", PYTHON, "python", "-", input=CHECK))
        finally:
            podman("pod", "rm", "-f", pod)


if __name__ == "__main__":
    main()
