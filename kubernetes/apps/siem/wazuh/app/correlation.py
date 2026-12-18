"""Run the fixed UniFi aggregate query on loopback and publish numeric gauges only."""
import base64
import http.client
import json
import ssl
import time
from pathlib import Path

SIGNALS = {"radius_24h", "tor_1h", "alien_1h"}
PATH = "/wazuh-alerts-4.x-*/_search?allow_no_indices=false&allow_partial_search_results=false"


def number(value):
    if type(value) is not int or value < 0:
        raise ValueError
    return value


def gauges(result, stamp):
    shards = result["_shards"]
    total = result["hits"]["total"]
    buckets = result["aggregations"]["signals"]["buckets"]
    if (result["timed_out"] is not False or result.get("terminated_early")
            or number(shards["failed"]) or not number(shards["total"])
            or number(shards["successful"]) != shards["total"]
            or result["hits"]["hits"] != [] or total["relation"] != "eq"
            or set(buckets) != SIGNALS):
        raise ValueError
    remaining = number(total["value"])
    lines = []
    for name in sorted(SIGNALS):
        bucket = buckets[name]
        docs = number(bucket["doc_count"])
        remaining -= docs
        missing = number(bucket["missing_id"]["doc_count"])
        unique = number(bucket["distinct_alerts"]["value"])
        if missing > docs or bool(unique) != (docs > missing):
            raise ValueError
        # A missing ID makes just this signal inconclusive.
        lines.append(f'wazuh_unifi_repeat_missing_ids{{signal="{name}"}} {missing}')
        if not missing:
            lines.append(f'wazuh_unifi_repeat_distinct{{signal="{name}"}} {unique}')
    if remaining:
        raise ValueError
    lines.append(f"wazuh_unifi_repeat_last_success_timestamp_seconds {stamp}")
    return "\n".join(lines) + "\n"


def collect():
    line, body = Path("/app/unifi-repeat.http").read_text().split("\n", 1)
    if line != "GET " + PATH.lstrip("/"):
        raise ValueError
    secret = Path("/run/repeat/password").read_bytes()
    auth = base64.b64encode(b"unifi_repeat_counts:" + secret).decode("ascii")
    ctx = ssl.create_default_context(cafile="/tls/ca.crt")
    client = http.client.HTTPSConnection("127.0.0.1", 9200, timeout=10, context=ctx)
    try:
        client.request("GET", PATH, body.encode(), {"Content-Type": "application/json",
                                                     "Authorization": "Basic " + auth})
        response = client.getresponse()
        if response.status != 200:
            raise ValueError
        data = response.read(65537)
        if len(data) > 65536:
            raise ValueError
        return gauges(json.loads(data), int(time.time()))
    finally:
        client.close()


if __name__ == "__main__":
    target = Path("/repeat/repeat.prom")
    temp = target.with_suffix(".tmp")
    while True:
        start = time.monotonic()
        try:
            temp.write_text(collect())
            temp.chmod(0o644)
            temp.replace(target)
        except Exception:
            # Preserve the timestamp of the last good sample. Never log query results.
            print("UniFi aggregate unavailable", flush=True)
        time.sleep(max(5, 60 - (time.monotonic() - start)))
