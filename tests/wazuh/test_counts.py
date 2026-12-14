"""Test both output minimization and the rendered MCP access boundary."""
import importlib.util
import json
from pathlib import Path
import subprocess
import unittest

import yaml

APPS = Path(__file__).resolve().parents[2] / "kubernetes/apps"
APP = APPS / "siem/wazuh/app"
spec = importlib.util.spec_from_file_location("counts", APP / "counts.py")
adapter = importlib.util.module_from_spec(spec)
spec.loader.exec_module(adapter)


def render(path):
    return {(o["kind"], o["metadata"]["name"]): o["spec"] for o in
            yaml.safe_load_all(subprocess.check_output(["kustomize", "build", path])) if "spec" in o}


def request(start="now-15m", end="now"):
    return {"query": {"bool": {"must": [{"range": {"timestamp": {"gte": start, "lte": end}}}]}},
            "size": 0, "aggs": {"by_rule": {"terms": {"size": 50}}}}


class Counts(unittest.TestCase):
    def test_build_fixed_queries(self):
        body = request()
        body["query"]["bool"]["must"].append({"script": "untrusted"})
        body["aggs"]["private"] = {"top_hits": {}}
        actual = adapter.query(body)
        self.assertEqual(actual["size"], 0)
        self.assertEqual(actual["query"]["bool"]["filter"], [
            {"range": {"timestamp": {"gte": "now-15m", "lte": "now"}}},
            {"terms": {"rule.id": ["100101", "100102"]}}])
        self.assertEqual(actual["aggs"], {"by_rule": {"terms": {"field": "rule.id", "size": 2}}})
        for bad in (request("now-5y"), request(end="now+1h"), request() | {"size": 1}):
            with self.assertRaises(ValueError):
                adapter.query(bad)

    def test_partial_results_are_not_counts(self):
        shard = {"total": 1, "successful": 1, "failed": 0}
        buckets = [{"key": "100101", "doc_count": 2, "extra": "private"}]
        data = {"timed_out": False, "_shards": shard, "hits": {"total": 2, "hits": ["private"]},
                "aggregations": {"by_rule": {"buckets": buckets}}}
        self.assertNotIn("private", json.dumps(adapter.counts(data)))
        for change in ({"timed_out": True}, {"_shards": shard | {"failed": 1}},
                       {"_shards": shard | {"total": 0}}, {"hits": {"total": 3}},
                       {"hits": {"total": {"relation": "gte", "value": 2}}}):
            with self.assertRaises(ValueError):
                adapter.counts(data | change)
        buckets[0]["key"] = "another-rule"
        with self.assertRaises(ValueError):
            adapter.counts(data)

    def test_rendered_identity(self):
        objects = render(APP)
        pod = objects["Deployment", "wazuh-read-mcp"]["template"]["spec"]
        self.assertFalse(pod["automountServiceAccountToken"])
        gen, envoy = pod["containers"]
        for c in [gen, envoy]:
            self.assertRegex(c["image"], "@sha256:[0-9a-f]{64}$")
            self.assertTrue(c["securityContext"]["readOnlyRootFilesystem"])
        env = {e["name"]: e["value"] for e in gen["env"]}
        self.assertEqual(env["MCP_HOST"], "127.0.0.1")
        self.assertEqual(env["AUTHLESS_ALLOW_WRITE"], "false")
        self.assertEqual(env["WAZUH_TOOLSETS"], "alerts")
        self.assertEqual(set(env["WAZUH_DISABLED_TOOLS"].split(",")), {
            "get_wazuh_alerts", "get_wazuh_alert_summary", "analyze_alert_patterns", "search_security_events"})
        self.assertEqual([v["name"] for v in gen["volumeMounts"]], ["temp"])
        core = objects["StatefulSet", "wazuh-core"]["template"]["spec"]
        readers = {c["name"] for c in core["containers"] + core["initContainers"]
                   if any(v["name"] == "counts" for v in c["volumeMounts"])}
        self.assertEqual(readers, {"security-sync", "audit-counts"})
        server = next(c for c in core["containers"] if c["name"] == "audit-counts")
        self.assertEqual({v["name"] for v in server["volumeMounts"]}, {"counts-code", "counts", "counts-tls"})

    def test_only_open_connector(self):
        objects = render(APP)
        policy = objects["NetworkPolicy", "wazuh-read-mcp"]
        self.assertEqual(policy["ingress"], [{"from": [{
            "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "mcp"}},
            "podSelector": {"matchLabels": {"app.kubernetes.io/name": "open-connector"}}}],
            "ports": [{"port": 9090, "protocol": "TCP"}]}])
        self.assertEqual({p["port"] for r in policy["egress"] for p in r["ports"]}, {53, 9443})
        self.assertEqual(objects["Certificate", "wazuh-read-mcp"]["commonName"], "wazuh-read-mcp")
        oc = render(APPS / "mcp/open-connector/app")
        self.assertEqual(oc["Service", "wazuh-read-mcp"]["externalName"],
                         "wazuh-read-mcp.siem.svc.cluster.local")
        env = oc["Deployment", "open-connector"]["template"]["spec"]["containers"][0]["env"]
        self.assertIn("wazuh-read-mcp", next(e["value"] for e in env
                                           if e["name"] == "OOMOL_CONNECT_EGRESS_TRUSTED_HOSTS").split(","))
