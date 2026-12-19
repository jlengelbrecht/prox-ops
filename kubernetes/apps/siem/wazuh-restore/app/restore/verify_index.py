"""Prove recovery on the empty loopback-only indexer. Emit counts and times only."""
import base64
import json
from pathlib import Path
import re
import ssl
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen

DASHBOARD = "homelab-security-overview-v1"
ALERTS = "wazuh-alerts-4.x-*"
SAVED = ".kibana*,.opensearch_dashboards*"
URL = "https://127.0.0.1:9200/"


def require(value, name):
    if not value:
        raise SystemExit(name + " failed")


def api(method, path, data=None):
    auth = base64.b64encode(b"admin:" + Path("/run/admin/password").read_bytes()).decode()
    headers = {"Content-Type": "application/json", "Authorization": "Basic " + auth}
    req = Request(URL + path, headers=headers, method=method,
                  data=json.dumps(data).encode() if data is not None else None)
    with urlopen(req, context=ssl.create_default_context(cafile="config/certs/ca.crt"), timeout=900) as response:
        return json.load(response)


def search(index, body):
    result = api("POST", index + "/_search", body)
    shards = result["_shards"]
    require(not result["timed_out"] and shards["successful"] == shards["total"] > 0, "search")
    return result


def overview():
    # Match the stable saved-object IDs. Never send panel contents to stdout.
    def fetch(keys):
        result = search(SAVED, {"size": 100, "query": {"ids": {"values": sorted(keys)}}})
        docs = {h["_id"]: h["_source"] for h in result["hits"]["hits"]}
        require(docs.keys() == keys, "saved objects")
        return docs

    key = "dashboard:" + DASHBOARD
    source = fetch({key})[key]
    dashboard = source["dashboard"]
    require(dashboard["title"] == "Homelab Security Overview", "title")
    panels = json.loads(dashboard["panelsJSON"])
    refs = {r["name"]: r["type"] + ":" + r["id"] for r in source["references"]}
    ids = {refs[p["panelRefName"]] for p in panels}
    require(len(panels) == len(ids) >= 13 and all(k.startswith("visualization:") for k in ids), "panels")
    cards = fetch(ids)
    pattern_id = DASHBOARD + "-alerts"
    markdown = 0
    for card in cards.values():
        vis = card["visualization"]
        query = json.loads(vis["kibanaSavedObjectMeta"]["searchSourceJSON"])
        if json.loads(vis["visState"])["type"] == "markdown":
            require(not card.get("references") and not query.get("indexRefName"), "markdown references")
            markdown += 1
            continue
        ref = query.get("indexRefName")
        require(isinstance(ref, str) and ref and card.get("references") == [
            {"type": "index-pattern", "id": pattern_id, "name": ref}], "panel references")
    require(markdown == 1, "markdown count")
    pattern, = fetch({"index-pattern:" + pattern_id}).values()
    require(pattern["index-pattern"]["title"] == ALERTS, "index pattern")
    print("overview_panels", len(cards), flush=True)


def restore():
    api("PUT", "_snapshot/drill", {"type": "fs", "settings": {
        "location": "/snapshots/ops08", "readonly": True}})
    repo = "_snapshot/drill/"
    candidates = api("GET", repo + "_all")["snapshots"]
    snap = max((s for s in candidates if s["state"] == "SUCCESS"), key=lambda s: s["end_time_in_millis"])
    age = int(time.time() - snap["start_time_in_millis"] / 1000)
    require(0 <= age <= 8 * 3600 and snap["include_global_state"] is False, "snapshot age or scope")
    require(re.fullmatch("[a-z0-9.:_-]+", snap["snapshot"]), "name")
    indices = snap["indices"]
    require(indices and all(n.startswith(("wazuh-", ".kibana", ".opensearch_dashboards")) for n in indices),
            "snapshot contents")
    print("native_age_seconds", age, "indices", len(indices), flush=True)
    result = api("POST", repo + snap["snapshot"] + "/_restore?wait_for_completion=true", {
        "indices": "wazuh-*," + SAVED, "include_global_state": False, "partial": False,
        "index_settings": {"index.number_of_replicas": 0}})["snapshot"]
    shards = result["shards"]
    require(shards["successful"] == shards["total"] > 0 and not shards["failed"]
            and set(result["indices"]) == set(indices), "restore")
    print("shards_restored", shards["total"], flush=True)


def baseline(rule):
    # The pre-rollout read-only connector returned a rolling 24-hour count.
    # Bracket the query second so we can distinguish possible boundary rows.
    expected = {"100101": 99, "100102": 969}[rule]
    counts = []
    for start, end in ((1797553462, 1797639861), (1797553461, 1797639862)):
        filters = [{"term": {"rule.id": rule}},
                   {"range": {"timestamp": {"gte": start * 1000, "lt": end * 1000, "format": "epoch_millis"}}}]
        result = search(ALERTS, {"size": 0, "track_total_hits": True, "query": {"bool": {"filter": filters}}})
        counts.append(result["hits"]["total"]["value"])
    print("baseline", rule, "expected", expected, "inner", counts[0], "outer", counts[1], flush=True)
    require(counts[0] <= expected <= counts[1], "pre-rollout count comparison")


def verify():
    try:
        with urlopen(URL, context=ssl.create_default_context(cafile="config/certs/ca.crt"), timeout=10):
            raise SystemExit("unexpected anonymous access")
    except HTTPError as error:
        require(error.code == 401, "anonymous access")
    require(api("GET", "")["cluster_name"] == "wazuh", "login")
    print("local login verified", flush=True)
    restore()
    overview()
    for rule in ("100101", "100102"):
        result = search(ALERTS, {"size": 0, "track_total_hits": True, "query": {"term": {"rule.id": rule}},
                                "aggs": {"latest": {"max": {"field": "timestamp"}}}})
        count = result["hits"]["total"]["value"]
        require(count > 0, "history")
        print("rule", rule, "count", count, "last_epoch", int(result["aggregations"]["latest"]["value"] / 1000),
              flush=True)
        baseline(rule)
    replay = json.loads(Path("/tls/replay.json").read_bytes())
    require(replay["rule"]["id"] == "100101" and replay["data"]["code"] == "403", "synthetic input")
    for _ in range(2):
        api("PUT", "drill-replay/_doc/denial?refresh=true", replay)
    result = search("drill-replay", {"query": {"match_all": {}}})
    require(result["hits"]["total"]["value"] == 1 and result["hits"]["hits"][0]["_source"] == replay, "replay")
    print("synthetic replay verified", flush=True)


if __name__ == "__main__":
    try:
        verify()
    except Exception:
        raise SystemExit("index verification failed") from None
