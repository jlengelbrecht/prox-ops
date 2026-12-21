"""Optional disposable four-container rehearsal. Use only the reviewed cached images."""
import base64
import json
import os
from pathlib import Path
import secrets
import subprocess
import tempfile
import time

import yaml

APP = Path(__file__).resolve().parents[2] / "kubernetes/apps/siem/copilot/app"


def podman(*args, **kwargs):
    return subprocess.check_output(["podman", *args], text=True, **kwargs).strip()


def start(pod, cfg, spec, values, mounts=None):
    image = spec["image"]
    repo, digest = image.split("@")
    pinned = repo.rsplit(":", 1)[0] + "@" + digest
    uid = spec["securityContext"]["runAsUser"]
    args = ["run", "-d", "--pull=never", "--pod", pod, "--user", f"{uid}:{uid}",
            "--cap-drop=all", "--security-opt=no-new-privileges",
            "--read-only", "--read-only-tmpfs=false", "--log-driver=k8s-file",
            "--log-opt=max-size=1mb"]
    for vol in spec["volumeMounts"]:
        path = vol["mountPath"]
        if mounts and path in mounts:
            args.extend(["-v", mounts[path]])
        elif vol["name"] == "config":
            args.extend(["-v", f"{cfg}:/config:ro"])
        else:
            args.extend(["--tmpfs", f"{path}:rw,mode=1777"])
    env = os.environ.copy()
    for item in spec.get("env", []):
        name = item["name"]
        if "valueFrom" in item:
            env[name] = values[item["valueFrom"]["secretKeyRef"]["key"]]
        else:
            env[name] = item["value"]
        args.extend(["--env", name])
    cmd = spec.get("command", [])
    if cmd:
        args.extend(["--entrypoint", json.dumps(cmd)])
    return podman(*args, pinned, *spec.get("args", []), env=env)


def verify(container, password=None):
    code = Path(__file__).with_name("synthetic.py").read_text()
    podman("exec", "-i", container, "python", "-c", code,
           "read" if password else "seed", input=password or "")


def ready(containers, specs):
    waiting = set(containers)
    deadline = time.monotonic() + 180
    while waiting and time.monotonic() < deadline:
        for name in sorted(waiting):
            probe = specs[name]["readinessProbe"]["exec"]["command"]
            try:
                podman("exec", containers[name], *probe, timeout=8, stderr=subprocess.DEVNULL)
                waiting.remove(name)
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
                continue
        if waiting:
            time.sleep(2)
    if waiting:
        raise SystemExit("Readiness timed out for " + ", ".join(sorted(waiting)))


def main():
    if not __debug__ or podman("info", "--format", "{{.Host.Security.Rootless}}") != "true":
        raise SystemExit("Use rootless Podman and enabled assertions.")
    docs = {d["kind"]: d for d in yaml.safe_load_all(
        subprocess.check_output(["kustomize", "build", APP.parent / "entra"]))}
    specs = {s["name"]: s for s in docs["StatefulSet"]["spec"]["template"]["spec"]["containers"]}
    data = docs["ExternalSecret"]["spec"]["target"]["template"]["data"]
    values = {k: secrets.token_hex(16) for k in data}
    values["TOTP_ENCRYPTION_KEY"] = base64.urlsafe_b64encode(os.urandom(32)).decode()
    with tempfile.TemporaryDirectory() as tmp:
        cfg = Path(tmp)
        for name in ("nginx.conf", "bootstrap.py"):
            f = cfg / name
            f.write_text(docs["ConfigMap"]["data"][name])
            f.chmod(0o644)
        cfg.chmod(0o755)
        pod = podman("pod", "create", "--network=none", "--share=net")
        try:
            containers = {n: start(pod, cfg, s, values) for n, s in specs.items()}
            ready(containers, specs)
            backend = containers["backend"]
            podman("exec", containers["mysql"], "sh", "-ec",
                   'set -- /var/run/mysqld/probe.*; test ! -e "$1"')
            verify(backend)
            podman("exec", "-i", backend, "python", "-",
                   input=Path(__file__).with_name("entra_smoke.py").read_text())
            # Restart only the backend. MySQL keeps its state.
            # Podman clears container tmpfs on restart, so retain the password only in memory.
            password = podman("exec", backend, "cat", "/run/first-login/admin")
            assert len(password) == 24
            rotated = "Zq8+" + secrets.token_hex(18)
            podman("exec", "-i", backend, "python", "-c", """
import httpx, sys
old, new = sys.stdin.read().splitlines()
with httpx.Client(base_url="http://127.0.0.1:5000/api") as client:
    token = client.post("/auth/login", json={"username": "admin", "password": old}).json()["token"]
    result = client.post("/auth/reset-password", headers={"Authorization": "Bearer " + token},
                         json={"username": "admin", "new_password": new})
    assert result.status_code == 200
""", input=password + "\n" + rotated)
            podman("restart", "-t", "10", backend)
            ready(containers, specs)
            verify(backend, rotated)
            for cid in containers.values():
                logs = podman("logs", cid, stderr=subprocess.STDOUT)
                assert "Admin user password:" not in logs and password not in logs and rotated not in logs
                assert not any(secret in logs for secret in values.values())
            print("PASS: probes, UI, origin rejection, login, Entra redirect and rollback, 3 alerts, admin rotation, API restart and log checks")
        finally:
            podman("pod", "rm", "-f", pod)


if __name__ == "__main__":
    main()
