"""Exercise a HelmRelease preStop against a cached LinuxServer image.

Run from the repo root with Docker, Python 3 and PyYAML. Pass the app and
its locally verified image digest, e.g. sonarr sha256:<64 hex digits>.
The test has no external network, credentials, live mounts or image pulls.
"""

import argparse
import re
import subprocess
import time
from pathlib import Path

import yaml


def docker(*args, timeout=30):
    return subprocess.check_output(["docker", *args], timeout=timeout, text=True).strip()


def test_shutdown(app, digest):
    namespace = {"sonarr": "media", "qbittorrent": "downloads"}[app]
    path = Path("kubernetes/apps", namespace, app, "app/helmrelease.yaml")
    values = yaml.safe_load(path.read_text())["spec"]["values"]
    container = values["controllers"][app]["containers"]["app"]
    hook = container["lifecycle"]["preStop"]["exec"]["command"]
    grace = values["defaultPodOptions"]["terminationGracePeriodSeconds"]
    caps = container["securityContext"]["capabilities"]
    if caps["drop"] != ["ALL"] or set(caps["add"]) != {"CHOWN", "SETUID", "SETGID"}:
        raise ValueError("Review the changed capability set before testing")
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        raise ValueError("Expected a pinned image digest")
    flags = [f"--cap-add={cap}" for cap in caps["add"]]
    for key in ("PUID", "PGID", "WEBUI_PORT", "TORRENTING_PORT"):
        if key in container["env"]:
            flags.append(f"--env={key}={container['env'][key]}")
    cid = docker(
        "run", "-d", "--pull=never", "--network=none", "--cap-drop=ALL",
        "--tmpfs=/config:rw,size=128m", *flags, f"lscr.io/linuxserver/{app}@{digest}",
    )
    try:
        url = {"sonarr": "8989/ping", "qbittorrent": "8080/"}[app]
        for _ in range(45):
            try:
                docker("exec", cid, "curl", "-fs", "--max-time", "2", "-o", "/dev/null",
                       f"http://127.0.0.1:{url}")
                break
            except subprocess.CalledProcessError:
                time.sleep(1)
        else:
            raise RuntimeError("Application never became ready")

        start = time.monotonic()
        docker("exec", cid, *hook, timeout=grace)
        pid = docker("exec", cid, "s6-svstat", "-o", "pid", f"/run/service/svc-{app}")
        if int(pid) > 0:
            raise RuntimeError("Service still running after preStop")
        remaining = max(1, int(grace - (time.monotonic() - start)))
        docker("stop", "-t", str(remaining), cid, timeout=remaining + 5)
        elapsed = time.monotonic() - start
        if docker("wait", cid) != "0" or elapsed >= grace:
            raise RuntimeError("Container did not exit cleanly within the pod grace period")
        print(f"PASS {app} {digest[:19]} stopped in {elapsed:.1f}s")
    finally:
        docker("rm", "-fv", cid)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("app", choices=["sonarr", "qbittorrent"])
    parser.add_argument("digest")
    args = parser.parse_args()
    test_shutdown(args.app, args.digest)
