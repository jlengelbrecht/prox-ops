"""Aggregate synthetic HTTP checks. Only the four test receivers may be contacted."""

import concurrent.futures
import http.client
import json
import socket
from collections import Counter
from pathlib import Path

RECEIVERS = ("tcp-8", "tcp-12", "http-8", "http-12")
SUFFIX = ".sec05-net-sink.svc.cluster.local"
CHECKS = {
    "start": ("POST", "/webhook/synthetic-v1"),
    "status": ("POST", "/webhook/synthetic-status-v1"),
    "method": ("GET", "/webhook/synthetic-v1"),
    "path": ("POST", "/unmatched"),
}


def check(case):
    receiver, route, test = case
    method, path = CHECKS[test]
    hostname = receiver + SUFFIX
    target = ("direct-" if route == "pod" else "") + hostname + "."
    port = 5678 if route == "pod" else 80
    counts = Counter()
    for _ in range(3):
        stage = "connect"
        client = http.client.HTTPConnection(target, port, timeout=4)
        try:
            client.connect()
            stage = "response"
            headers = {"Host": hostname, "Content-Type": "application/json", "Connection": "close"}
            client.request(method, path, body=b"{}" if method == "POST" else None, headers=headers)
            response = client.getresponse()
            matched = response.status == 200 and response.read(128) == receiver.encode()
            counts["match" if matched else str(response.status)] += 1
        except socket.gaierror:
            counts["dns-error"] += 1
        except (OSError, http.client.HTTPException) as exc:
            counts[stage + "-" + type(exc).__name__] += 1
        finally:
            client.close()
    return "/".join(case), dict(counts)


cases = [(r, route, test) for r in RECEIVERS for route in ("service", "pod") for test in CHECKS]
with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
    results = dict(pool.map(check, cases))
summary = json.dumps(results, separators=(",", ":"))
print(summary, flush=True)
Path("/dev/termination-log").write_text(summary, encoding="utf-8")
