"""Seed only the disposable test indexer and verify the operator's exact request."""
import json
from pathlib import Path
import time
from urllib.request import Request, urlopen


def request(method, path, body):
    req = Request("http://127.0.0.1:9200/" + path, method=method, data=json.dumps(body).encode(),
                  headers={"Content-Type": "application/json"})
    with urlopen(req, timeout=15) as response:
        return json.load(response)


index = "wazuh-alerts-4.x-synthetic"
template = json.loads(Path("/fixtures/template.json").read_text())
request("PUT", index, {"mappings": template["mappings"], "settings": {
    "index.mapping.total_fields.limit": 10000, "number_of_shards": 1, "number_of_replicas": 0}})
now = int(time.time()) * 1000


def seed(identifier, minutes=10, *, ips=None, **overrides):
    doc = {
        "location": "10.20.66.1",
        "timestamp": now - minutes * 60000,
        "rule": {"id": "100301" if ips else "100317"},
        "decoder": {"name": "unifi-gateway-ips" if ips else "unifi-network-cef"},
        "data": {"unifi": {"ips_list": ips} if ips else {"event_class": "534"}},
        **overrides,
    }
    if identifier:
        doc["id"] = "private-" + identifier
    request("POST", index + "/_doc", doc)


seed("a", 120)
seed("a", 120)
seed("b")
seed(None)
for i in range(4):
    seed(str(i), ips="tor")
seed("c", ips="alien")
seed("old", 1450)
seed("late", 65, ips="tor")
seed("future", -5)
seed("unknown", ips="other")
seed("baseline", rule={"id": "100201"})
seed("class", data={"unifi": {"event_class": "543"}})
seed("decoder", decoder={"name": "other"})
seed("sender", location="192.0.2.1")
seed("raw", full_log="private-raw")
seed("history", ips="tor", previous_output="private-history")
request("POST", index + "/_refresh", {})

line, body = Path("/fixtures/query.http").read_text().split("\n", 1)
assert line == "GET wazuh-alerts-4.x-*/_search?allow_no_indices=false&allow_partial_search_results=false"
result = request("GET", line.split()[1], json.loads(body))
assert not result["timed_out"] and result["_shards"]["failed"] == 0
assert result["hits"]["hits"] == [] and "private-" not in json.dumps(result)
assert result["hits"]["total"] == {"value": 9, "relation": "eq"}
buckets = result["aggregations"]["signals"]["buckets"]
assert set(buckets) == {"radius_24h", "tor_1h", "alien_1h"}
for key, expected in [("radius_24h", (4, 2, 1)), ("tor_1h", (4, 4, 0)), ("alien_1h", (1, 1, 0))]:
    b = buckets[key]
    assert (b["doc_count"], b["distinct_alerts"]["value"], b["missing_id"]["doc_count"]) == expected
    assert b["first_seen"]["value"] == now - (120 if key == "radius_24h" else 10) * 60000
    assert b["last_seen"]["value"] == now - 10 * 60000

empty = json.loads(body)
empty["query"]["bool"]["filter"].append({"match_none": {}})
quiet = request("GET", line.split()[1], empty)
assert not quiet["timed_out"] and quiet["_shards"]["failed"] == 0
for b in quiet["aggregations"]["signals"]["buckets"].values():
    assert b["doc_count"] == b["distinct_alerts"]["value"] == b["missing_id"]["doc_count"] == 0
    assert b["first_seen"]["value"] is None and b["last_seen"]["value"] is None
