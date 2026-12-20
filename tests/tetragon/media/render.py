"""Compare both new guards with the two independently validated Sonarr guards."""
from pathlib import Path
import subprocess
import sys

import yaml

HERE = Path(__file__).resolve().parent
MEDIA = HERE.parents[2] / "kubernetes/apps/media"
NAMES = """
bookstack bookstack-mariadb-dbdump bookstack-mariadb-standalone cleanuparr fileflows
maintainerr notifiarr overseerr plex prowlarr radarr tautulli tautulli-newsletter-sync
uptime-kuma wizarr
""".split()
CONTAINERS = "app backup bookstack copy-script dump exportarr gluetun sync uptime-kuma vpn-exporter".split()


def select(key, values):
    return {"matchExpressions": [{"key": key, "operator": "In", "values": values}]}


def render(folder, kind):
    # Run the pilot's full hook and scope checks before converting to guest identities.
    for test in ("socket", "sonarr"):
        subprocess.run([sys.executable, "-IB", HERE.parent / test / "render.py", folder], check=True)
        (folder / "observe.yaml").rename(folder / (test + ".yaml"))
    resources = list(yaml.safe_load_all(subprocess.check_output(
        ["kustomize", "build", MEDIA / "tetragon-policies/app"])))
    policies = {r["metadata"]["name"]: r for r in resources}
    cron, = [r for r in yaml.safe_load_all((MEDIA / "tautulli/app/newsletter-sync.yaml").read_text())
             if r and r["kind"] == "CronJob"]
    labels = cron["spec"]["jobTemplate"]["spec"]["template"]["metadata"]["labels"]
    if labels["app.kubernetes.io/name"] != "tautulli-newsletter-sync":
        raise SystemExit("Missing newsletter label")
    workers = policies["sonarr-runtime-socket"]["spec"]["nodeSelector"]
    for suffix in ("xmrig", "runtime-socket"):
        template = policies["sonarr-" + suffix]
        guard = policies["media-" + suffix]
        mode = guard["spec"]["options"][0]["value"]
        if mode not in ("monitor", "enforce") or template["spec"]["options"][0]["value"] != "enforce":
            raise SystemExit("Unexpected mode")
        template["metadata"]["name"] = "media-" + suffix
        spec = template["spec"]
        spec["nodeSelector"] = workers
        spec["podSelector"] = select("app.kubernetes.io/name", NAMES)
        spec["containerSelector"] = select("name", CONTAINERS)
        spec["options"][0]["value"] = mode
        if guard != template:
            raise SystemExit("Unexpected media scope, hook or action")
    # The isolated VM has no Kubernetes API. Each caller has a separate executable.
    if kind not in ("socket", "sonarr"):
        raise SystemExit("Unknown test")
    guest = yaml.safe_load((folder / (kind + ".yaml")).read_text())
    guest["spec"]["options"][0]["value"] = "enforce"
    (folder / "pilot.yaml").write_text(yaml.safe_dump(guest).replace("/probe", "/pilot"))
    guest["metadata"]["name"] = guest["metadata"]["name"].replace("sonarr-", "media-")
    guest["spec"]["options"][0]["value"] = "monitor"
    (folder / "observe.yaml").write_text(yaml.safe_dump(guest))
    if kind == "socket":
        (folder / "observer.yaml").unlink()


if __name__ == "__main__":
    render(Path(sys.argv[1]), sys.argv[2])
