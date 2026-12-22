"""Offline CoPilot Overview test. Requires rootless Podman, cached pins and no live inputs."""
import base64
import json
import os
from pathlib import Path
import secrets
import subprocess
import tempfile
import time

import bcrypt
import yaml
from smoke import APP, podman, ready, start

HERE = Path(__file__).resolve().parent
WAZUH = APP.parents[1] / "wazuh/app"


def image(path, name):
    containers = yaml.safe_load(path.read_text())["spec"]["template"]["spec"]["containers"]
    ref, digest = next(c["image"] for c in containers if c["name"] == name).split("@")
    assert digest.startswith("sha256:")
    return ref.rsplit(":", 1)[0] + "@" + digest


def openssl(root, *args):
    return subprocess.run(["openssl", *args], cwd=root, stdin=subprocess.DEVNULL, text=True,
                          check=True, capture_output=True).stdout.strip()


def cert(root, name, usage):
    cfg = root / name
    cfg.mkdir()
    (cfg / "ca.crt").write_bytes((root / "ca.crt").read_bytes())
    (root / "ext").write_text(f"subjectAltName=DNS:{name}.test,DNS:localhost,IP:127.0.0.1\nextendedKeyUsage={usage}\n")
    openssl(root, "req", "-new", "-newkey", "rsa:2048", "-nodes", "-subj", f"/CN={name}",
            "-keyout", f"{name}/tls.key", "-out", "req.csr")
    openssl(root, "x509", "-req", "-days", "1", "-in", "req.csr", "-CA", "ca.crt",
            "-CAkey", "ca.key", "-CAcreateserial", "-extfile", "ext", "-out", f"{name}/tls.crt")
    return cfg


def mount(cfg):
    # Only disposable files beneath the private TemporaryDirectory are shared.
    for file in cfg.iterdir():
        file.chmod(0o444)
    cfg.chmod(0o755)
    return f"{cfg}:/fixture:ro"


def indexer(pod, root, admin, reader):
    cfg = cert(root, "wazuh-indexer", "serverAuth,clientAuth")
    users = {"_meta": {"type": "internalusers", "config_version": 2}}
    for user, pw, role in (("admin", admin, "all_access"), ("copilot_overview", reader, "copilot_overview")):
        users[user] = {"hash": bcrypt.hashpw(pw.encode(), bcrypt.gensalt(prefix=b"2a")).decode(),
                       "opendistro_security_roles": [role]}
    (cfg / "users.yml").write_text(yaml.safe_dump(users))
    (cfg / "role.yml").write_bytes((HERE / "role.yml").read_bytes())
    (cfg / "opensearch.yml").write_bytes((WAZUH / "opensearch.yml").read_bytes())
    index = podman("run", "-d", "--pod", pod, "--pull=never", "--cap-drop=all",
                   "--security-opt=no-new-privileges", "--user", "1000:1000", "--log-driver=none",
                   "--tmpfs", "/var/lib/wazuh-indexer:rw,mode=1777",
                   "--tmpfs", "/var/log/wazuh-indexer:rw,mode=1777",
                   "--tmpfs", "/snapshots:rw,mode=1777",
                   "-e", "OPENSEARCH_JAVA_OPTS=-Xms512m -Xmx512m",
                   "-v", mount(cfg), "--entrypoint", "/bin/bash",
                   image(WAZUH / "statefulset.yaml", "indexer"), "-ec", """
mkdir -p config/certs
cp /fixture/{tls.key,tls.crt,ca.crt} config/certs/
cp /fixture/opensearch.yml config/opensearch.yml
cp /fixture/users.yml config/opensearch-security/internal_users.yml
echo >> config/opensearch-security/roles.yml
cat /fixture/role.yml >> config/opensearch-security/roles.yml
exec /entrypoint.sh opensearchwrapper
""")
    return index


def wait_index(index):
    for _ in range(90):
        if podman("inspect", "--format", "{{.State.Running}}", index) != "true":
            raise RuntimeError("Indexer exited")
        status = podman("exec", index, "sh", "-c",
                        "curl -s --max-time 3 --cacert /fixture/ca.crt -o /dev/null "
                        "-w '%{http_code}' https://127.0.0.1:9200/ || true")
        if status == "401":
            return
        time.sleep(2)
    raise RuntimeError("Indexer readiness timeout")


def run_probe(container, filename, *inputs):
    result = subprocess.run(["podman", "exec", "-i", container, "python3", "-c",
                             (HERE / filename).read_text()], input=json.dumps(inputs),
                            text=True, timeout=100, capture_output=True)
    print(result.stdout, end="", flush=True)
    if result.returncode:
        lines = [line.strip() for line in result.stderr.splitlines() if line.startswith("  File ")]
        raise RuntimeError(f"{filename} failed at {lines[-1] if lines else 'unknown line'}")


def proxies(pod, root, local, reader):
    nginx = image(APP.parent / "access/deployment.yaml", "proxy")
    ids = {}
    for name in ("gateway", "client"):
        cfg = cert(root, name, "serverAuth" if name == "gateway" else "clientAuth")
        (cfg / "nginx.conf").write_bytes((HERE / f"{name}.conf").read_bytes())
        if name == "gateway":
            basic = base64.b64encode(("copilot_overview:" + reader).encode()).decode()
            (cfg / "reader.conf").write_text(f'proxy_set_header Authorization "Basic {basic}";\n')
            password_hash = bcrypt.hashpw(local.encode(), bcrypt.gensalt(prefix=b"2a")).decode()
            (cfg / "htpasswd").write_text(f"fixture:{password_hash}\n")
        ids[name] = podman(
            "run", "-d", "--pull=never", "--pod", pod, "--cap-drop=all", "--read-only",
            "--security-opt=no-new-privileges", "--user", "101:101", "--log-driver=none",
            "--tmpfs", "/tmp:rw,mode=1777", "-v", mount(cfg), "--entrypoint",
            "nginx", nginx, "-c", "/fixture/nginx.conf", "-g", "daemon off;")
    return ids["gateway"]


def pilot(pod, root):
    docs = {doc["kind"]: doc for doc in yaml.safe_load_all(
        subprocess.check_output(["kustomize", "build", APP.parent / "entra"]))}
    specs = {s["name"]: s for s in docs["StatefulSet"]["spec"]["template"]["spec"]["containers"]}
    values = {k: secrets.token_hex(16) for k in docs["ExternalSecret"]["spec"]["target"]["template"]["data"]}
    values["TOTP_ENCRYPTION_KEY"] = base64.urlsafe_b64encode(os.urandom(32)).decode()
    cfg = root / "pilot"
    cfg.mkdir()
    cfg.chmod(0o755)
    for name in ("nginx.conf", "bootstrap.py"):
        f = cfg / name
        f.write_text(docs["ConfigMap"]["data"][name])
        f.chmod(0o644)
    containers = {n: start(pod, cfg, s, values) for n, s in specs.items()}
    ready(containers, specs)
    return containers["backend"]


def main():
    if not __debug__ or podman("info", "--format", "{{.Host.Security.Rootless}}") != "true":
        raise SystemExit("Use rootless Podman with assertions enabled")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        openssl(root, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj",
                "/CN=lab", "-keyout", "ca.key", "-out", "ca.crt")
        admin, reader, local = (secrets.token_hex(20) for _ in range(3))
        pod = podman("pod", "create", "--network=none", "--share=net")
        try:
            index = indexer(pod, root, admin, reader)
            gateway = proxies(pod, root, local, reader)
            backend = pilot(pod, root)
            wait_index(index)
            run_probe(index, "index_probe.py", admin, reader, "seed")
            ca = (root / "ca.crt").read_text()
            run_probe(backend, "probe.py", local, ca, "connect")
            statuses = podman("exec", gateway, "cat", "/tmp/resize.status").splitlines()
            assert statuses and set(statuses) == {"403"}, "Expected a denied resize request"
            print("PASS gateway denied all observed resize attempts", flush=True)
            run_probe(index, "index_probe.py", admin, reader, "verify")
            podman("stop", "--time", "2", gateway)
            run_probe(backend, "probe.py", local, ca, "revoked")
        finally:
            podman("pod", "rm", "-f", pod)


if __name__ == "__main__":
    main()
