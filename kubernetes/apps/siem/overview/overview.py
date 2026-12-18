"""Build OpenSearch Dashboards 2.19 saved objects for Wazuh 4.14. No network access."""
import json
from urllib.parse import quote

DASHBOARD = "homelab-security-overview-v1"
PATTERN = DASHBOARD + "-alerts"
TITLE = "Homelab Security Overview"
FAULTS = ("100213", "100214", "100221", "100222", "100223", "100224", "100225",
          "100231", "100232", "100233", "100234", "100235")
CARDS = (
    ("threats", "No block reported", ("100211",), "UniFi threats"),
    ("blocked", "Blocked threats", ("100212",), "UniFi Network"),
    ("logins", "Admin login failures", ("100210",), "UniFi Network"),
    ("faults", "Availability faults", FAULTS, "Device, loop or AP"),
    ("denials", "API denials", ("100101",), "Kubernetes · 401 / 403"),
    ("bindings", "Binding requests", ("100102",), "RBAC · accepted"),
)
REPEATS = (
    ("radius", "Slow RADIUS · 24h", "100317", "unifi-network-cef", "24h", "event_class:534", 2),
    ("tor", "Tor IPS checksum failures · 1h", "100301", "unifi-gateway-ips", "1h", "ips_list:tor", 4),
    ("alien", "Alien IPS checksum failures · 1h", "100301", "unifi-gateway-ips", "1h", "ips_list:alien", 4),
)
INDEX_REF = "kibanaSavedObjectMeta.searchSourceJSON.index"


def compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def expression(ids):
    return "rule.id:(" + " OR ".join(ids) + ")"


def search(ids=(), query=None):
    source = {"query": {"language": "lucene", "query": query or (expression(ids) if ids else "")}, "filter": []}
    if ids or query:
        source["indexRefName"] = INDEX_REF
    return {"searchSourceJSON": compact(source)}


def discover(ids):
    state = f"(columns:!(rule.id,rule.description),index:'{PATTERN}',query:(language:lucene,query:'{expression(ids)}'))"
    return "/app/discover#/?_g=(time:(from:now-24h,to:now))&_a=" + quote(state, safe="!:,'")


def agg(number, kind, schema="metric", **params):
    return {"id": str(number), "enabled": True, "type": kind, "schema": schema, "params": params}


def trend(series):
    filters = [{"input": {"language": "lucene", "query": expression(ids)}, "label": name}
               for _, name, ids, _ in series]
    return [agg(1, "count", customLabel="Alerts"),
            agg(2, "date_histogram", "segment", field="timestamp", interval="auto", min_doc_count=0),
            agg(3, "filters", "group", filters=filters)]


def build():
    objects = [{"type": "index-pattern", "id": PATTERN, "references": [],
                "migrationVersion": {"index-pattern": "7.6.0"},
                "attributes": {"title": "wazuh-alerts-4.x-*", "timeFieldName": "timestamp"}}]
    panels, refs = [], []

    def panel(key, title, box, kind, params, aggs=(), ids=(), query=None):
        x, y, w, h = box
        oid = DASHBOARD + "-" + key
        ref = "panel_" + key
        vis = {"title": title, "type": kind, "params": params, "aggs": aggs}
        attrs = {"title": "Homelab · " + title, "visState": compact(vis), "uiStateJSON": "{}",
                 "kibanaSavedObjectMeta": search(ids, query)}
        objects.append({"type": "visualization", "id": oid, "attributes": attrs,
                        "migrationVersion": {"visualization": "7.10.0"},
                        "references": [{"name": INDEX_REF, "type": "index-pattern", "id": PATTERN}] if ids or query else []})
        refs.append({"name": ref, "type": "visualization", "id": oid})
        panels.append({"panelIndex": key, "panelRefName": ref, "version": "2.19.0",
                       "gridData": {"x": x, "y": y, "w": w, "h": h, "i": key},
                       "embeddableConfig": {}, "title": title})

    for i, (key, name, ids, text) in enumerate(CARDS):
        params = {"addTooltip": True, "addLegend": False, "type": "metric",
                  "metric": {"labels": {"show": True}, "style": {"fontSize": 32},
                             "percentageMode": False, "useRanges": False, "metricColorMode": "None"}}
        if key == "threats":
            params["metric"].update(useRanges=True, metricColorMode="Labels", colorSchema="Green to Red",
                                    colorsRange=[{"from": 0, "to": 1}, {"from": 1, "to": 1e9}])
        panel(key, name, (8*i, 0, 8, 6), "metric", params, [agg(1, "count", customLabel=text)], ids)

    for x, key, title, series in [(0, "network", "UniFi · security alerts", CARDS[:3]),
                                   (24, "cluster", "Kubernetes · audit alerts", CARDS[4:])]:
        panel(key, title, (x, 6, 24, 11), "histogram",
              {"type": "histogram", "addTooltip": True, "addLegend": True, "legendPosition": "bottom",
               "seriesParams": [{"show": True, "type": "histogram", "mode": "stacked",
                                 "data": {"id": "1", "label": "Alerts"}, "valueAxis": "ValueAxis-1"}]},
              trend(series), [rid for card in series for rid in card[2]])

    all_ids = [rid for card in CARDS for rid in card[2]]
    panel("details", "Selected rules · indexed alerts", (0, 17, 27, 15), "table",
          {"perPage": 7, "showTotal": False},
          [agg(1, "count", customLabel="Alerts"),
           agg(2, "terms", "bucket", field="rule.id", size=len(all_ids), order="desc", orderBy="1", customLabel="Rule"),
           agg(3, "terms", "bucket", field="rule.description", size=10, order="desc", orderBy="1", customLabel="Detection"),
           agg(4, "max", field="timestamp", customLabel="Latest")], all_ids)
    links = [f"[{name}]({discover(ids)})" for _, name, ids, _ in CARDS]
    notes = "\n\n".join([
        "**UniFi**  ·  " + "  ·  ".join(links[:4]),
        "**Kubernetes**  ·  " + "  ·  ".join(links[4:]),
        "Check the action in UniFi before responding. Accepted ClusterRoleBinding requests can include dry runs and reconciliation.",
        "**Coverage**  ·  Indexed alert counts only. AP rules suppress repeats. Host, endpoint and Tetragon activity is excluded.",
        "**Quiet feed?**  Check WazuhCoreUnavailable and WazuhAuditDeliveryFailed in [Grafana](https://grafana.homelab0.org/alerting/list). Check UniFi delivery separately.",
    ])
    panel("investigate", "Investigate in Discover · last 24 hours", (27, 17, 21, 15),
          "markdown", {"markdown": notes, "fontSize": 13, "openLinksInNewTab": True})
    for i, (key, name, rid, decoder, window, condition, limit) in enumerate(REPEATS):
        query = (f'rule.id:{rid} AND location:"10.20.66.1" AND decoder.name:"{decoder}" '
                 f'AND data.unifi.{condition} AND timestamp:[now-{window} TO now}} '
                 'AND NOT _exists_:full_log AND NOT _exists_:previous_output')
        params = {"addTooltip": True, "addLegend": False, "type": "metric",
                  "metric": {"labels": {"show": True}, "style": {"fontSize": 32},
                             "percentageMode": False, "useRanges": True, "metricColorMode": "Labels",
                             "colorSchema": "Green to Red",
                             "colorsRange": [{"from": 0, "to": limit}, {"from": limit, "to": 1e9}]}}
        panel(key, name, (16*i, 32, 16, 7), "metric", params,
              [agg(1, "cardinality", field="id", customLabel=f"Distinct alerts · warn at {limit}")],
              query=query)

    objects.append({"type": "dashboard", "id": DASHBOARD, "references": refs,
                    "migrationVersion": {"dashboard": "7.9.3"},
                    "attributes": {"title": TITLE, "description": "Indexed alerts for selected UniFi and Kubernetes rules",
                                   "timeRestore": True, "timeFrom": "now-24h", "timeTo": "now",
                                   "refreshInterval": {"pause": False, "value": 60000},
                                   "optionsJSON": compact({"useMargins": True, "hidePanelTitles": False}),
                                   "panelsJSON": compact(panels), "kibanaSavedObjectMeta": search()}})
    return objects


if __name__ == "__main__":
    for obj in build():
        print(compact(obj))
