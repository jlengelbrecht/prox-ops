"""Temporary isolated KRT receiver. No cluster identities, external traffic or production data."""
import errno
import http.client
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
import socket
import ssl
import subprocess
import threading
import time

CLIENT = "krt05-reader.invalid"
ROW = 512
LIMIT = 3


# Same framing and mTLS checks as siem/wazuh/app/krt.py.
def unique(pairs):
    obj = dict(pairs)
    if len(pairs) != len(obj):
        raise ValueError
    return obj

class Busy(Exception):
    pass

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


class Verdicts:
    """Only the three verified test outcomes. The production journal remains Post-only."""
    def __init__(self):
        self.rows = []

    def commit(self, batch, now):
        if batch != [{"trial": str(n), "result": "EACCES"} for n in range(1, 4)]:
            raise ValueError
        if self.rows:
            return 0
        self.rows = batch
        return len(batch)

    def publish(self):
        pass


# Bind but do not listen. No connection is possible until the third denial.
server = Receiver(("127.0.0.1", 8446), Handler, bind_and_activate=False)
server.server_bind()
server.timeout = 5


def offline():
    with socket.socket() as probe:
        probe.settimeout(2)
        if probe.connect_ex(server.server_address) != errno.ECONNREFUSED:
            raise RuntimeError("expected lab receiver outage")


def identity(name, san):
    # One-use certificates in the selected Pod's memory-backed scratch.
    subprocess.run(["/usr/bin/openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt",
                    "ec_paramgen_curve:P-256", "-nodes", "-days", "1", "-keyout", name + ".key",
                    "-out", name + ".crt", "-subj", "/CN=" + name, "-addext", "subjectAltName=" + san],
                   cwd="/tmp", check=True, capture_output=True, timeout=8)


def recover(outcomes):
    offline()
    os.umask(0o077)
    identity("server", "IP:127.0.0.1")
    identity("reader", "DNS:" + CLIENT)
    server.tls = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH, cafile="/tmp/reader.crt")
    server.tls.verify_mode = ssl.CERT_REQUIRED
    server.tls.load_cert_chain("/tmp/server.crt", "/tmp/server.key")
    client = ssl.create_default_context(cafile="/tmp/server.crt")
    client.load_cert_chain("/tmp/reader.crt", "/tmp/reader.key")
    server.journal = Verdicts()
    with server:
        server.server_activate()
        for expected in (b"3", b"0"):
            worker = threading.Thread(target=server.handle_request, daemon=True)
            worker.start()
            conn = http.client.HTTPSConnection(*server.server_address, context=client, timeout=5)
            try:
                conn.request("POST", "/krt", json.dumps(outcomes), {"Content-Type": "application/json"})
                response = conn.getresponse()
                if response.status != 200 or response.read(16) != expected:
                    raise RuntimeError("unexpected lab receiver acknowledgement")
            finally:
                conn.close()
                worker.join(timeout=6)
            if worker.is_alive() or server.journal.rows != outcomes:
                raise RuntimeError("incomplete lab recovery")
