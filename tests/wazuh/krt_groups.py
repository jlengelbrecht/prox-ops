"""Exercise the repository's runtime notification grouping in a networkless lab."""
import datetime as dt
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import queue
import select
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import time
import urllib.request

AM = "quay.io/prometheus/alertmanager@sha256:abb750ac7b63116761c16dd481ae92496fbe04721686c0920f0fa4d0728cd4a6"
PYTHON = "python@sha256:78387bc3881b8273120a12ebe6c1ab22b018ccc2c9adf565ae1ac9b536e184ea"


def config():
    import yaml
    stack = Path(__file__).resolve().parents[2] / "kubernetes/apps/observability/kube-prometheus-stack/app"
    secret = yaml.safe_load((stack / "alertmanager-externalsecret.yaml").read_text())
    template = secret["spec"]["target"]["template"]["data"]["alertmanager.yaml"]
    # Drop receiver templates before parsing. Never render credentials.
    settings = yaml.safe_load(template.split("\nreceivers:", 1)[0])
    route = settings["route"]
    if route["group_by"] != ["alertname", "namespace"]:
        raise ValueError("review notification grouping")
    # Accelerate only the clock used for the first group and its updates.
    route.update(group_wait="1s", group_interval="2s")
    names = {route["receiver"]} | {r["receiver"] for r in route["routes"]}
    settings["receivers"] = [
        dict(name=n, webhook_configs=[dict(url="http://127.0.0.1:8181/sink", send_resolved=True)])
        for n in sorted(names)
    ]
    return settings


def run(records=(), replay=None):
    with TemporaryDirectory() as tmp:
        binary = Path(tmp) / "alertmanager"
        cid = subprocess.check_output(["docker", "create", "--network=none", AM], text=True).strip()
        try:
            subprocess.run(["docker", "cp", cid + ":/bin/alertmanager", str(binary)], check=True)
        finally:
            subprocess.run(["docker", "rm", "-v", cid], check=True, stdout=subprocess.DEVNULL)
        binary.chmod(0o555)
        # Only the private staging copy needs to be readable by container UID 65534.
        script = Path(tmp) / "lab.py"
        script.write_bytes(Path(__file__).read_bytes())
        script.chmod(0o444)
        cmd = ["docker", "run", "--rm", "--cidfile", str(Path(tmp) / "id"), "-i", "--network=none", "--cap-drop=ALL",
               "--security-opt=no-new-privileges", "--read-only", "--user=65534:65534",
               "--tmpfs=/tmp:rw,noexec,nosuid,size=32m,mode=1777",
               "-v", f"{binary}:/bin/alertmanager:ro",
               "-v", f"{script}:/lab.py:ro", PYTHON, "python", "-IB", "/lab.py", "sink"]
        with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as proc:
            try:
                print(json.dumps([config(), records]), file=proc.stdin, flush=True)
                if records:
                    if not select.select([proc.stdout], [], [], 45)[0] or proc.stdout.readline().strip() != "GROUPED":
                        raise RuntimeError("notification did not precede recovery")
                    # Start the lab manager only after receiving the independent notification.
                    detected = replay(records)
                    print(json.dumps(detected), file=proc.stdin, flush=True)
                output, _ = proc.communicate(timeout=45)
                if proc.returncode:
                    raise RuntimeError("isolated notification test failed")
                print(output, end="")
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
                    cidfile = Path(tmp) / "id"
                    if cidfile.exists():
                        subprocess.run(["docker", "rm", "-fv", cidfile.read_text().strip()], check=False,
                                       stdout=subprocess.DEVNULL)


def sink():
    inbox = queue.Queue()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            inbox.put(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(200)
            self.end_headers()

    def request(path, data=None):
        req = urllib.request.Request("http://127.0.0.1:9093" + path,
                                     json.dumps(data).encode() if data is not None else None,
                                     {"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=3) as result:
            result.read()

    def check(expected):
        results = []
        for _ in expected:
            group = inbox.get(timeout=10)
            labels = group["groupLabels"]
            results.append((group["receiver"], group["status"], labels["alertname"],
                            labels["namespace"], len(group["alerts"])))
        if sorted(results) != sorted(expected):
            raise RuntimeError("grouping or destination changed")
        try:
            inbox.get(timeout=4.5)
        except queue.Empty:
            return
        raise RuntimeError("duplicate or unexpected notification")

    settings, records = json.loads(sys.stdin.readline())
    Path("/tmp/am.yml").write_text(json.dumps(settings))
    with HTTPServer(("127.0.0.1", 8181), Handler) as server:
        Thread(target=server.serve_forever, daemon=True).start()
        proc = subprocess.Popen(["/bin/alertmanager", "--config.file=/tmp/am.yml", "--storage.path=/tmp/data",
                                 "--cluster.listen-address=", "--web.listen-address=127.0.0.1:9093",
                                 "--log.level=error"])
        try:
            for _ in range(50):
                try:
                    request("/-/ready")
                    break
                except OSError:
                    time.sleep(0.1)
            else:
                raise RuntimeError("local Alertmanager unavailable")
            runtime = "TetragonMinerPolicyMatch"
            outage = "WazuhTetragonDeliveryFailed"
            labels = [dict(alertname=runtime, component="tetragon", namespace="media", severity="high",
                           workload=w) for w in ("one", "two")]
            labels.append(dict(alertname=outage, component="tetragon", namespace="siem", severity="warning",
                               deployment="wazuh-krt-reader"))
            start = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=10)).isoformat()
            batch = [dict(labels=item, startsAt=start) for item in labels]
            expected = [("discord", "firing", runtime, "media", 2), ("discord", "firing", outage, "siem", 1)]
            if records:
                expected.append(("discord", "firing", "KRT05SentinelDenied", "krt-canary", 1))
                for record in records:
                    # Keep the incident key stable. Trial numbers never enter notification labels.
                    event = dict(alertname="KRT05SentinelDenied", namespace="krt-canary", severity="high",
                                 component="tetragon", policy=record["policy"])
                    request("/api/v2/alerts", [dict(labels=event, startsAt=start)])
            for _ in range(3):
                request("/api/v2/alerts", batch)
            check(expected)
            if records:
                print("GROUPED", flush=True)
                recovered = json.loads(sys.stdin.readline())
                if recovered != records:
                    raise RuntimeError("Wazuh replay did not match the confirmed trials")
                # Inject the same fingerprint after recovery to exercise deduplication.
                # Wazuh has no production notification route for this test rule.
                request("/api/v2/alerts", [dict(labels=event, startsAt=start)])
            end = dt.datetime.now(dt.timezone.utc).isoformat()
            request("/api/v2/alerts", [dict(batch[-1], endsAt=end)])
            request("/api/v2/alerts", batch[:2])
            check([("discord", "resolved", outage, "siem", 1)])
            if records:
                print("Three confirmed KRT-05 denials produced one local Discord group")
            print("Local sinks passed: one runtime group, one delivery group, only delivery resolved, no page")
        finally:
            proc.terminate()
            proc.wait(timeout=5)
            server.shutdown()


if __name__ == "__main__":
    if sys.argv[1:] == ["sink"]:
        sink()
    else:
        run()
