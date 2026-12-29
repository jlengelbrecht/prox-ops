"""Two rootless pods on a temporary internal-only network. No Kubernetes credentials."""
import json
import secrets
import subprocess
import tempfile
from contextlib import ExitStack
from pathlib import Path

import yaml
from rehearse import WAZUH, indexer, openssl, pilot, run_probe, wait_index
from smoke import podman, start

OVERLAY = WAZUH.parents[1] / "indexer-monitor"
SERVICE = "wazuh-indexer-monitor.siem.svc.cluster.local"


def write(root, directory, name, content):
    path = root / directory
    path.mkdir(exist_ok=True)
    path.chmod(0o755)
    file = path / name
    if file.exists():
        file.unlink()
    file.write_text(content)
    file.chmod(0o444)


def renew(root, role, wrong=False):
    ca = role + "-ca"
    key = ("-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes")
    if not (root / (ca + ".crt")).exists():
        openssl(root, "req", "-x509", *key, "-days", "1", "-subj", "/CN=" + ca,
                "-keyout", ca + ".key", "-out", ca + ".crt")
    client = role == "client"
    subject = "copilot-indexer-monitor" if client else SERVICE
    if wrong:
        subject = "excluded.test"
    usage = "clientAuth" if client else "serverAuth\nsubjectAltName=DNS:" + subject
    (root / "ext").write_text("extendedKeyUsage=" + usage + "\n")
    openssl(root, "req", "-new", *key, "-subj", "/CN=" + subject, "-out", "leaf.csr", "-keyout", "leaf.key")
    openssl(root, "x509", "-req", "-days", "1", "-in", "leaf.csr", "-extfile", "ext",
            "-CA", ca + ".crt", "-CAkey", ca + ".key", "-CAcreateserial", "-out", "leaf.crt")
    # Mirror projected Secret updates by switching both files together.
    path = root / role
    path.mkdir(exist_ok=True)
    path.chmod(0o755)
    slot = path / secrets.token_hex(6)
    slot.mkdir()
    slot.chmod(0o755)
    for ext in ("crt", "key"):
        f = slot / ("tls." + ext)
        (root / ("leaf." + ext)).rename(f)
        f.chmod(0o444)
        if not (path / f.name).is_symlink():
            (path / f.name).symlink_to("current/" + f.name)
    (path / "new").symlink_to(slot.name)
    (path / "new").replace(path / "current")


def credentials(root, reader, local):
    # Exercise the actual ESO template with the shared Sprig functions in Helm.
    doc = yaml.safe_load((OVERLAY / "prepare/reader.yaml").read_text())
    files = doc["spec"]["target"]["template"]["data"]
    chart = root / "render"
    chart.mkdir(exist_ok=True)
    (chart / "templates").mkdir(exist_ok=True)
    (chart / "Chart.yaml").write_text("apiVersion: v2\nname: rehearsal\nversion: 0.0.1\n")
    fragment = "apiVersion: v1\nkind: Secret\nmetadata: {name: test}\nstringData:\n"
    for name, body in files.items():
        fragment += "  " + name + ": |\n    {{- with .Values }}\n"
        fragment += "".join("    " + line + "\n" for line in body.splitlines()) + "    {{- end }}\n"
    (chart / "templates/secret.yaml").write_text(fragment)
    values = {"client": local, "reader": reader, "index": "wazuh-alerts-4.x-2026.01.01"}
    for override in ({"index": "*"}, {"client": reader}, {"reader": ""}, {}):
        result = subprocess.run(["helm", "template", "monitor", str(chart), "-f", "-"],
                                input=json.dumps(values | override), text=True, capture_output=True)
        if override:
            assert result.returncode
        else:
            assert result.returncode == 0, "Credential template failed"
            for name, content in yaml.safe_load(result.stdout)["stringData"].items():
                write(root, "reader", name, content)


def proxy(root, pod, role, peer):
    docs = list(yaml.safe_load_all(subprocess.check_output(["kustomize", "build", OVERLAY / role])))
    spec = next(d for d in docs if d["kind"] == "StatefulSet")["spec"]["template"]["spec"]
    container = next(c for c in spec["containers"] if c["name"] == "indexer-monitor")
    config = next(d for d in docs if d["kind"] == "ConfigMap" and
                  d["metadata"]["name"].startswith("indexer-monitor-nginx-"))
    write(root, role + "-conf", "nginx.conf", config["data"]["nginx.conf"])
    write(root, role + "-trust", "ca.crt", (root / (peer + "-ca.crt")).read_text())
    paths = {"/config": role + "-conf", "/identity": role, "/peer": role + "-trust",
             "/reader": "reader", "/indexer-ca": "indexer-ca"}
    mounts = {path: f"{root / directory}:{path}:ro" for path, directory in paths.items()}
    return start(pod, None, container, {}, mounts)


def check(backend, local, status, *, wait_ready=False):
    # Retry only the positive readiness probe. A denial must hold on the first attempt.
    assert not wait_ready or status == 200
    code = """
import httpx, sys, time
auth = ("monitor", sys.stdin.read())
attempts = int(sys.argv[1])
with httpx.Client(trust_env=False, timeout=2) as c:
    for attempt in range(attempts):
        try:
            result = c.get("http://127.0.0.1:19200/_cluster/health", auth=auth).status_code
        except httpx.TransportError:
            result = None
        if result not in (None, 502, 503, 504) or attempt == attempts - 1:
            break
        time.sleep(0.25)
    print(result)
"""
    attempts = "20" if wait_ready else "1"
    actual = podman("exec", "-i", backend, "python", "-c", code, attempts, input=local, timeout=15)
    assert actual == str(status), (actual, status)


def main():
    if not __debug__ or podman("info", "--format", "{{.Host.Security.Rootless}}") != "true":
        raise SystemExit("Use rootless Podman with assertions enabled")
    with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
        root = Path(tmp)
        net = "monitor-" + secrets.token_hex(6)
        podman("network", "create", "--internal", net)
        stack.callback(podman, "network", "rm", net)
        assert json.loads(podman("network", "inspect", net))[0]["internal"]

        def isolated(*args):
            pod = podman("pod", "create", "--network", net, "--share=net", *args)
            stack.callback(podman, "pod", "rm", "-f", pod)
            return pod

        server = isolated("--network-alias", SERVICE)
        client = isolated()
        admin, reader, local = ("Aa9Z" + secrets.token_hex(22) for _ in range(3))
        credentials(root, reader, local)
        openssl(root, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj",
                "/CN=lab", "-keyout", "ca.key", "-out", "ca.crt")
        write(root, "indexer-ca", "ca.crt", (root / "ca.crt").read_text())
        index = indexer(server, root, admin, reader)
        renew(root, "client")
        renew(root, "gateway")
        gateway = proxy(root, server, "gateway", "client")
        proxy(root, client, "client", "gateway")
        backend = pilot(client, root)
        wait_index(index)
        ca = (root / "gateway-ca.crt").read_text()
        run_probe(index, "index_probe.py", admin, reader, "seed", "internal")
        run_probe(backend, "probe.py", local, ca, "connect", "internal")
        run_probe(index, "index_probe.py", admin, reader, "verify", "internal")
        for role, denied in (("client", 403), ("gateway", 502)):
            renew(root, role, wrong=True)
            check(backend, local, denied)
            renew(root, role)
            check(backend, local, 200)
            print("PASS rejected wrong identity and recovered after renewal of", role, flush=True)
        for phase, status in (("withdraw", 403), ("restore", 200)):
            run_probe(index, "index_probe.py", admin, reader, phase, "internal")
            check(backend, local, status)
        podman("stop", "--time", "2", gateway)
        run_probe(backend, "probe.py", local, ca, "revoked", "internal")
        podman("start", gateway)
        check(backend, local, 200, wait_ready=True)
        print("PASS gateway recovery")
        # A new upstream password invalidates the old one even before nginx reload.
        new_reader, new_local = ("Zx6B" + secrets.token_hex(22) for _ in range(2))
        run_probe(index, "index_probe.py", admin, new_reader, "restore", "internal")
        check(backend, local, 401)
        credentials(root, new_reader, new_local)
        podman("restart", "--time", "2", gateway)
        check(backend, new_local, 200, wait_ready=True)
        check(backend, local, 403)
        run_probe(backend, "probe.py", new_local, ca, "rotated", "internal")
        print("PASS rotated upstream and connector passwords, previous credentials rejected")


if __name__ == "__main__":
    main()
