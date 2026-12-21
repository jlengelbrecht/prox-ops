"""Rehearse initial admin adoption in a disposable, network-disabled pilot."""
import base64
import os
from pathlib import Path
import secrets
import subprocess
import tempfile

import yaml

from smoke import APP, podman, ready, start, verify


def stack(path):
    docs = list(yaml.safe_load_all(subprocess.check_output(["kustomize", "build", path])))
    pod = next(d for d in docs if d["kind"] == "StatefulSet")["spec"]["template"]["spec"]
    return {s["name"]: s for s in pod["containers"]}


def main():
    if not __debug__ or podman("info", "--format", "{{.Host.Security.Rootless}}") != "true":
        raise SystemExit("Use rootless Podman with assertions")
    specs = stack(APP)
    overlay = APP.parent / "commission"
    migration = stack(overlay)["backend"]
    values = {v["valueFrom"]["secretKeyRef"]["key"]: secrets.token_hex(16)
              for c in specs.values() for v in c.get("env", []) if "valueFrom" in v}
    values["TOTP_ENCRYPTION_KEY"] = base64.urlsafe_b64encode(os.urandom(32)).decode()
    staged = "Ab9!" + secrets.token_hex(18)
    rotated = "Zq8+" + secrets.token_hex(18)
    with tempfile.TemporaryDirectory(dir="/dev/shm") as tmp:
        cfg = Path(tmp) / "cfg"
        cfg.mkdir(mode=0o755)
        cfg.chmod(0o755)
        for name in ("nginx.conf", "bootstrap.py"):
            (cfg / name).write_bytes((APP / name).read_bytes())
            (cfg / name).chmod(0o644)
        pod = podman("pod", "create", "--network=none", "--share=net")
        try:
            containers = {n: start(pod, cfg, spec, values) for n, spec in specs.items()}
            ready(containers, specs)
            first = containers["backend"]
            verify(first)
            hashed = podman("exec", "-i", first, "python", "-c",
                            "import bcrypt,sys;print(bcrypt.hashpw(sys.stdin.buffer.read(),"
                            "bcrypt.gensalt(rounds=10, prefix=b'2a')).decode())", input=staged)
            podman("stop", "-t", "10", first)
            data = Path(tmp)
            for name in ("admin-hash", "commission-code", "commission"):
                (data / name).mkdir()
                (data / name).chmod(0o777 if name == "commission" else 0o755)
            (data / "admin-hash/hash").write_text(hashed)
            (data / "admin-hash/hash").chmod(0o444)
            (data / "commission-code/commission.py").write_bytes((overlay / "commission.py").read_bytes())
            (data / "commission-code/commission.py").chmod(0o444)
            mounts = {"/run/" + n: f"{data}/{n}:/run/{n}:" + ("rw" if n == "commission" else "ro")
                      for n in ("commission-code", "admin-hash", "commission")}
            backend = start(pod, cfg, migration, values, mounts)
            containers["backend"] = backend
            specs["backend"] = migration
            ready(containers, specs)
            assert (data / "commission/admin-v1.done").exists()
            verify(backend, staged)
            # Rotate through the regular authenticated CoPilot API in this isolated pod.
            podman("exec", "-i", backend, "python", "-c", """
import httpx,sys
old,new=sys.stdin.read().splitlines()
with httpx.Client(base_url='http://127.0.0.1:5000/api') as c:
    token=c.post('/auth/login',json=dict(username='admin',password=old)).json()['token']
    changed=c.post('/auth/reset-password',headers={'Authorization':'Bearer '+token},
                   json=dict(username='admin',new_password=new))
    assert changed.status_code==200
""", input=staged+"\n"+rotated)
            podman("restart", "-t", "10", backend)
            ready(containers, specs)
            verify(backend, rotated)
            # Match the next transition. Reuse the running test database, but
            # replace the backend with the rendered Entra version and no mounts
            # from the one-time adoption. Confirm the rotated login still works.
            podman("stop", "-t", "10", backend)
            specs["backend"] = stack(APP.parent / "entra")["backend"]
            clean = start(pod, cfg, specs["backend"], values)
            containers["backend"] = clean
            ready(containers, specs)
            verify(clean, rotated)
            for cid in [first, backend, *containers.values()]:
                logs = podman("logs", cid, stderr=subprocess.STDOUT)
                assert all(secret not in logs for secret in [hashed, staged, rotated, *values.values()])
            print("PASS: existing database, admin adoption, retained alerts, API password rotation, restart, clean transition, logs")
        finally:
            podman("pod", "rm", "-f", pod)


if __name__ == "__main__":
    main()
