"""Test both output minimization and the rendered MCP access boundary."""
import importlib.util
from pathlib import Path
import ssl
import subprocess
import unittest
from unittest.mock import MagicMock, patch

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
        expected = {
            "hits": {"total": {"value": 2, "relation": "eq"}},
            "aggregations": {"by_rule": {"buckets": [{"key": "100101", "doc_count": 2}]}},
        }
        self.assertEqual(adapter.counts(data), expected)
        self.assertEqual(adapter.counts(data | {"hits": {"total": {"value": 2, "relation": "eq"}}}), expected)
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
        self.assertEqual({v["name"] for v in server["volumeMounts"]}, {"counts-code", "counts", "counts-tls", "indexed-signals"})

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

    def test_only_the_counts_client_can_send_queries(self):
        server = adapter.Server(("127.0.0.1", 0), MagicMock(), bind_and_activate=False)
        self.addCleanup(server.server_close)
        server.context = MagicMock()
        socket = MagicMock()
        client = server.context.wrap_socket.return_value.__enter__.return_value
        for name in ("wazuh-audit-reader", "wazuh-sync"):
            client.getpeercert.return_value = {"subject": ((("commonName", name),),)}
            with self.assertRaises(ssl.SSLError):
                server.finish_request(socket, ("127.0.0.1", 1234))
            server.RequestHandlerClass.assert_not_called()
        client.getpeercert.return_value = {"subject": ((("commonName", "wazuh-read-mcp"),),)}
        server.finish_request(socket, ("127.0.0.1", 1234))
        server.RequestHandlerClass.assert_called_once_with(client, ("127.0.0.1", 1234), server)

    def test_real_tool_inventory_and_counts(self):
        # Check each image update against the actual MCP server with no external network.
        pod = render(APP)["Deployment", "wazuh-read-mcp"]["template"]["spec"]
        gen = pod["containers"][0]
        env = [arg for e in gen["env"] for arg in ("-e", f"{e['name']}={e['value']}")]
        script = """
import json
import sys
import threading
from contextlib import ExitStack
from http.server import HTTPServer
from unittest.mock import patch

from fastapi.testclient import TestClient
from wazuh_mcp_server.server import app

sys.path.insert(0, "/probe")
import counts

# Use the real adapter over loopback. Substitute only the indexer response.
sample = {"hits": {"total": {"value": 5, "relation": "eq"}},
          "aggregations": {"by_rule": {"buckets": [
              {"key": "100101", "doc_count": 3}, {"key": "100102", "doc_count": 2}]}}}
with (
    HTTPServer(("127.0.0.1", 9200), counts.Handler) as server,
    patch.object(counts, "search", return_value=sample) as search,
    TestClient(app, base_url="http://127.0.0.1:3000") as client,
    ExitStack() as cleanup,
):
    threading.Thread(target=server.serve_forever, daemon=True).start()
    cleanup.callback(server.shutdown)
    headers = {"Accept": "application/json, text/event-stream"}
    def call(method, params):
        body = {"jsonrpc": "2.0", "method": method, "params": params}
        if not method.startswith("notifications/"):
            body["id"] = 1
        response = client.post("/mcp", json=body, headers=headers)
        response.raise_for_status()
        if method == "initialize":
            headers["Mcp-Session-Id"] = response.headers["Mcp-Session-Id"]
            headers["MCP-Protocol-Version"] = response.json()["result"]["protocolVersion"]
        if response.content:
            return response.json()["result"]
    call("initialize", {"protocolVersion": "2025-11-25", "capabilities": {},
                        "clientInfo": {"name": "smoke", "version": "1"}})
    call("notifications/initialized", {})
    tools = call("tools/list", {})["tools"]
    assert [t["name"] for t in tools] == ["get_alerts_aggregated"]
    assert tools[0]["annotations"]["readOnlyHint"] is True
    for args, window in [({"timestamp_start": "now-15m"}, "now-15m"), ({}, "now-24h")]:
        result = call("tools/call", {"name": "get_alerts_aggregated", "arguments": args})
        assert not result.get("isError"), result
        text = result["content"][0]["text"]
        data = json.loads(text[text.index("{"):])
        assert data["total_alerts"] == 5
        assert {r["rule_id"]: r["count"] for r in data["top_rules"]} == {"100101": 3, "100102": 2}
        assert not data["by_level"] and not data["top_agents"]
        search.assert_called_once()
        filters = search.call_args.args[0]["query"]["bool"]["filter"]
        assert filters[0] == {"range": {"timestamp": {"gte": window, "lte": "now"}}}
        search.reset_mock()
    refusal = call("tools/call", {"name": "get_wazuh_alerts", "arguments": {}})
    assert refusal["isError"] is True
    assert "Tool 'get_wazuh_alerts' is disabled on this server" in refusal["content"][0]["text"]
"""
        subprocess.run(["podman", "run", "--rm", "-i", "--network", "none", "--cap-drop", "ALL",
                        "--security-opt", "no-new-privileges", "--read-only",
                        "-v", f"{APP}/counts.py:/probe/counts.py:ro", *env, gen["image"], "python", "-"],
                       input=script, text=True, check=True, timeout=90)


class IndexMetrics(unittest.TestCase):
    @patch.object(adapter.time, "time", return_value=1797206400)
    @patch.object(adapter, "_search")
    def test_only_complete_fixed_aggregates_advance_the_probe(self, search, clock):
        shard = {"total": 1, "successful": 1, "failed": 0}
        bucket = {"key": "100101", "doc_count": 3, "latest": {"value": 1797206399012.0}}
        data = {"timed_out": False, "_shards": shard, "hits": {"total": 3},
                "aggregations": {"by_rule": {"buckets": [bucket]}}}
        search.return_value = data
        self.assertEqual(adapter.index_metrics(), (
            'wazuh_audit_index_timestamp_seconds{signal="100101"} 1797206399\n'
            'wazuh_audit_index_timestamp_seconds{signal="100102"} 0\n'
            'wazuh_audit_index_success_timestamp_seconds 1797206400\n'
        ))
        expected = adapter.query(request("now-24h"))
        expected["aggs"]["by_rule"]["aggs"] = {"latest": {"max": {"field": "timestamp"}}}
        search.assert_called_once_with(expected)
        self.assertNotIn("latest", str(adapter.search(adapter.query(request()))))
        for change in ({"timed_out": True}, {"_shards": shard | {"failed": 1}}, {"hits": {"total": 4}}):
            search.return_value = data | change
            with self.assertRaises(ValueError):
                adapter.index_metrics()
        search.return_value = data
        for bad in (None, "text", float("nan"), 0, 1797206400, 1797206578000):
            bucket["latest"]["value"] = bad
            with self.assertRaises(ValueError):
                adapter.index_metrics()
        search.side_effect = OSError
        with self.assertRaises(OSError):
            adapter.index_metrics()

    def test_isolated_export_and_heartbeat(self):
        objects = render(APP)
        pod = objects["StatefulSet", "wazuh-core"]["template"]["spec"]
        monitor = objects["PodMonitor", "wazuh-notify"]["podMetricsEndpoints"][0]
        drop, keep, labels = monitor["metricRelabelings"]
        self.assertRegex("signal", "^(" + labels["regex"] + ")$")
        for name, owner, prefix in [("journal", "audit-receiver", "journal"), ("indexed", "audit-counts", "index")]:
            volume = name + "-signals"
            mounts = {c["name"]: m.get("readOnly", False) for c in pod["containers"] + pod["initContainers"]
                      for m in c["volumeMounts"] if m["name"] == volume}
            self.assertEqual(mounts, {owner: False, "notify": True})
            self.assertRegex(f"node_textfile_mtime_seconds;/{name}/{name}.prom", drop["regex"])
            for suffix in ("", "_success"):
                self.assertRegex(f"wazuh_audit_{prefix}{suffix}_timestamp_seconds", "^(" + keep["regex"] + ")$")
