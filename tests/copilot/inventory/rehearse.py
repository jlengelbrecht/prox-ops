"""Offline inventory rehearsal. Run with PYTHONPATH=tests/copilot and PyYAML."""
import base64
import json
import os
from pathlib import Path
import secrets
import subprocess
import tempfile

import yaml
from smoke import APP, podman, ready, start

HERE = Path(__file__).resolve().parent


def image(path, name):
    spec = yaml.safe_load(path.read_text())["spec"]["template"]["spec"]
    ref, digest = next(c["image"] for c in spec["containers"] if c["name"] == name).split("@")
    assert digest.startswith("sha256:")
    return ref.rsplit(":", 1)[0] + "@" + digest


def proxies(pod, root, manager_cert, password):
    # Keep the CA key and temp directory private. Mount only each peer's own files.
    def openssl(*args):
        subprocess.run(["openssl", *args], cwd=root, check=True, capture_output=True)

    openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj",
            "/CN=lab", "-keyout", "ca.key", "-out", "ca.crt")
    nginx = image(APP.parent / "access/deployment.yaml", "proxy")
    for role in ("manager", "client"):
        cfg = root / role
        cfg.mkdir()
        (cfg / "ca.crt").write_bytes((root / "ca.crt").read_bytes())
        (cfg / "nginx.conf").write_text((HERE / f"{role}.conf").read_text())
        (cfg / "ext").write_text(f"subjectAltName=DNS:{role}.test\nextendedKeyUsage=" +
                                 ("clientAuth" if role == "client" else "serverAuth") + "\n")
        openssl("req", "-new", "-newkey", "rsa:2048", "-nodes", "-subj", f"/CN={role}.test",
                "-keyout", f"{role}/{role}.key", "-out", f"{role}.csr")
        openssl("x509", "-req", "-days", "1", "-in", f"{role}.csr", "-CA", "ca.crt",
                "-CAkey", "ca.key", "-CAcreateserial", "-extfile", f"{role}/ext",
                "-out", f"{role}/{role}.crt")
        if role == "manager":
            (cfg / "wazuh.crt").write_text(manager_cert + "\n")
            basic = base64.b64encode(("labcopilot:" + password).encode()).decode()
            (cfg / "fixture-auth.conf").write_text(f'proxy_set_header Authorization "Basic {basic}";\n')
        for file in cfg.iterdir():
            file.chmod(0o444)
        cfg.chmod(0o755)
        podman("run", "-d", "--pull=never", "--pod", pod, "--cap-drop=all", "--read-only",
               "--security-opt=no-new-privileges", "--user", "101:101", "--log-driver=none",
               "--tmpfs", "/tmp:rw,mode=1777", "-v", f"{cfg}:/config:ro", "--entrypoint",
               "nginx", nginx, "-c", "/config/nginx.conf", "-g", "daemon off;")


def main():
    if not __debug__ or podman("info", "--format", "{{.Host.Security.Rootless}}") != "true":
        raise SystemExit("Requires rootless Podman and assertions")
    docs = {d["kind"]: d for d in yaml.safe_load_all(
        subprocess.check_output(["kustomize", "build", APP.parent / "entra"]))}
    specs = {s["name"]: s for s in docs["StatefulSet"]["spec"]["template"]["spec"]["containers"]}
    values = {k: secrets.token_hex(16) for k in docs["ExternalSecret"]["spec"]["target"]["template"]["data"]}
    values["TOTP_ENCRYPTION_KEY"] = base64.urlsafe_b64encode(os.urandom(32)).decode()
    manager = image(APP.parents[1] / "wazuh/app/statefulset.yaml", "manager")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        cfg = root / "pilot"
        cfg.mkdir()
        cfg.chmod(0o755)
        for name in ("nginx.conf", "bootstrap.py"):
            f = cfg / name
            f.write_text(docs["ConfigMap"]["data"][name])
            f.chmod(0o644)
        pod = podman("pod", "create", "--network=none", "--share=net")
        try:
            bootstrap, reader = ("Xz9@" + secrets.token_hex(14) for _ in range(2))
            manager_id = podman("run", "-d", "--pull=never", "--pod", pod, "--log-driver=none",
                                "--security-opt=no-new-privileges", "--cap-drop=all",
                                "--cap-add=CHOWN,DAC_OVERRIDE,FOWNER,SETGID,SETUID,SYS_CHROOT,KILL",
                                "--env", "API_USERNAME=wazuh-wui", "--env", "API_PASSWORD", manager,
                                env=dict(os.environ, API_PASSWORD=bootstrap))
            containers = {n: start(pod, cfg, s, values) for n, s in specs.items()}
            ready(containers, specs)
            cert = podman("exec", manager_id, "cat", "/var/ossec/api/configuration/ssl/server.crt")
            proxies(pod, root, cert, reader)
            # Never pass credentials in argv or print the raw API responses.
            setup = json.dumps([bootstrap, reader, cert, (root / "ca.crt").read_text()])
            probe = (HERE / "probe.py").read_text()
            result = subprocess.run(["podman", "exec", "-i", containers["backend"], "python", "-"],
                                    input="fixture = " + setup + "\n" + probe, timeout=150,
                                    capture_output=True, text=True)
            for line in result.stdout.splitlines():
                if line.startswith("PASS "):
                    print(line, flush=True)
            if result.returncode:
                import re
                lines = re.findall(r'File "<stdin>", line (\d+)', result.stderr)
                where = int(lines[-1]) - 1 if lines else "unknown"
                raise SystemExit(f"Failed at probe.py line {where} (response redacted)")
        finally:
            podman("pod", "rm", "-f", pod)


if __name__ == "__main__":
    main()
