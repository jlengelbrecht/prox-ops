"""Read one closed UTC day on loopback. Publish a single atomic, numeric snapshot."""
import base64
from datetime import datetime, time as clock, timedelta, timezone
import http.client
import json
from pathlib import Path
import ssl
import time
from zoneinfo import ZoneInfo

RULES = ("100101", "100102", "100202", "100211", "100212", "100240", "100301", "100317")
SEARCH = "/wazuh-alerts-4.x-*/_search?allow_no_indices=false&allow_partial_search_results=false"
EASTERN = ZoneInfo("America/New_York")
OUTPUT = Path("/daily/daily.prom")


def window(now):
    end = datetime.combine(now.astimezone(timezone.utc).date(), clock(), timezone.utc)
    scheduled = datetime.combine(end.date(), clock(8), EASTERN)
    return end, scheduled


def query(end):
    return {
        "size": 0, "_source": False, "track_total_hits": True, "timeout": "8s",
        "query": {"range": {"timestamp": {
            "gte": (end - timedelta(days=1)).isoformat(), "lt": end.isoformat()}}},
        "aggs": {"selected": {"filters": {"filters": {
            rule: {"term": {"rule.id": rule}} for rule in RULES}}}},
    }


def number(value):
    if type(value) is not int or not 0 <= value < 2**53:
        raise ValueError
    return value


def render(result, now):
    shards = result["_shards"]
    hits = result["hits"]
    buckets = result["aggregations"]["selected"]["buckets"]
    if (result["timed_out"] is not False or result.get("terminated_early")
            or number(shards["failed"]) or not number(shards["total"])
            or number(shards["successful"]) != shards["total"]
            or hits["hits"] != [] or hits["total"]["relation"] != "eq"
            or set(buckets) != set(RULES)):
        raise ValueError
    counts = {rule: number(buckets[rule]["doc_count"]) for rule in RULES}
    total = number(hits["total"]["value"])
    if sum(counts.values()) > total:
        raise ValueError
    end, scheduled = window(now)
    lines = [f'wazuh_daily_documents{{signal="{rule}"}} {count}' for rule, count in counts.items()]
    lines.extend([f'wazuh_daily_documents{{signal="total"}} {total}',
                  f"wazuh_daily_end_timestamp_seconds {int(end.timestamp())}",
                  f"wazuh_daily_send_timestamp_seconds {int(scheduled.timestamp())}",
                  f"wazuh_daily_success_timestamp_seconds {int(now.timestamp())}"])
    return "\n".join(lines) + "\n"


def collect(now):
    password = Path("/run/daily/password").read_bytes()
    auth = base64.b64encode(b"daily_summary_counts:" + password).decode("ascii")
    ctx = ssl.create_default_context(cafile="/tls/ca.crt")
    client = http.client.HTTPSConnection("127.0.0.1", 9200, timeout=12, context=ctx)
    try:
        body = json.dumps(query(window(now)[0])).encode()
        client.request("POST", SEARCH, body, {"Content-Type": "application/json",
                                             "Authorization": "Basic " + auth})
        response = client.getresponse()
        if response.status != 200:
            raise ValueError
        data = response.read(65537)
        if len(data) > 65536:
            raise ValueError
        return render(json.loads(data), now)
    finally:
        client.close()


def due(last, now):
    end, scheduled = window(now)
    # Refresh hourly for health, at UTC midnight and at the local delivery time.
    return (last is None or last > now or now - last >= timedelta(hours=1)
            or last < end or last < scheduled <= now)


if __name__ == "__main__":
    last = None
    while True:
        now = datetime.now(timezone.utc)
        if due(last, now):
            try:
                temp = OUTPUT.with_suffix(".tmp")
                temp.write_text(collect(now))
                temp.chmod(0o644)
                temp.replace(OUTPUT)
                last = now
            except Exception:
                # A failed search must never replace the previous snapshot with zeros.
                print("Daily Wazuh counts unavailable", flush=True)
        time.sleep(30)
