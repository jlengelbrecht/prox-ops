"""Local Wazuh native snapshots. Network operations only during security-sync."""
import base64
import json
from pathlib import Path
import ssl
import sys
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen

REPO = Path("/snapshots/ops08")
OPTIONS = {"indices": "wazuh-*,.kibana*,.opensearch_dashboards*",
           "include_global_state": False, "partial": False, "ignore_unavailable": False}
POLICY = {
    "description": "OPS-08 local staging",
    "creation": {"schedule": {"cron": {"expression": "30 5,11,17,23 * * *", "timezone": "UTC"}},
                 "time_limit": "25m"},
    # Only copies created by this policy, in the dedicated local repository.
    "deletion": {"schedule": {"cron": {"expression": "0 4 * * *", "timezone": "UTC"}},
                 "condition": {"max_age": "7d", "min_count": 8}, "time_limit": "30m"},
    "snapshot_config": {**OPTIONS, "repository": "ops08"},
}


def request(method, path, body=None):
    auth = base64.b64encode(b"admin:" + Path("/run/admin/password").read_bytes()).decode()
    req = Request("https://127.0.0.1:9200/" + path, method=method,
                  headers={"Authorization": "Basic " + auth, "Content-Type": "application/json"},
                  data=json.dumps(body).encode() if body is not None else None)
    with urlopen(req, context=ssl.create_default_context(cafile="config/certs/ca.crt"), timeout=40) as response:
        return json.load(response)


def existing(path):
    try:
        return request("GET", path)
    except HTTPError as exc:
        if exc.code != 404:
            raise
        return None


def configure():
    repo = "_snapshot/ops08"
    settings = {"type": "fs", "settings": {"location": str(REPO), "compress": "true"}}
    if existing(repo) is None:
        request("PUT", repo, settings)
    if request("GET", repo)["ops08"] != settings:
        raise ValueError("repository conflict")
    path = "_plugins/_sm/policies/ops08"
    if existing(path) is None:
        request("POST", path, POLICY)
    policy = request("GET", path)["sm_policy"]
    if not policy["enabled"] or any(policy.get(k) != v for k, v in POLICY.items()):
        raise ValueError("policy conflict")
    # Commission once. Never replace an existing recovery point on restart.
    if not (REPO / "index.latest").exists():
        result = request("PUT", repo + "/seed?wait_for_completion=true", OPTIONS)["snapshot"]
        if result["state"] != "SUCCESS":
            raise ValueError("initial snapshot failed")


def evidence(repo):
    # The pinned indexer stores a big-endian repository generation and a JSON
    # manifest. Require a successful, published snapshot with both data sets.
    generation = (repo / "index.latest").read_bytes()
    if len(generation) != 8:
        raise ValueError
    manifest = repo / ("index-" + str(int.from_bytes(generation, "big")))
    if manifest.stat().st_size > 16 * 1024 * 1024:
        raise ValueError
    catalog = json.loads(manifest.read_bytes())
    indices = catalog["indices"]
    alerts, dashboards = set(), set()
    for name, meta in indices.items():
        if name.startswith("wazuh-alerts-4.x-"):
            alerts.update(meta["snapshots"])
        elif name.startswith((".kibana", ".opensearch_dashboards")):
            dashboards.update(meta["snapshots"])

    def published(snap):
        return int((repo / ("snap-" + snap["uuid"] + ".dat")).stat().st_mtime)

    latest = max(published(snap) for snap in catalog["snapshots"]
                 if snap["state"] == 1 and snap["uuid"] in alerts & dashboards)
    seed = next((published(snap) for snap in catalog["snapshots"] if snap["name"] == "seed"), 0)
    return latest, seed


def watch():
    # No credentials, no index requests. Failed reads leave a stale metric.
    target = Path("/snapshot-signals/native.prom")
    temp = target.with_suffix(".tmp")
    while True:
        try:
            stamp, seed = evidence(REPO)
            temp.write_text(f"wazuh_native_snapshot_timestamp_seconds {stamp}\n"
                            f"wazuh_seed_snapshot_timestamp_seconds {seed}\n")
            temp.replace(target)
        except Exception:
            print("Native snapshot evidence unavailable", flush=True)
        time.sleep(300)


if __name__ == "__main__":
    if sys.argv[1:] == ["configure"]:
        configure()
    elif sys.argv[1:] == ["watch"]:
        watch()
    else:
        sys.exit(2)
