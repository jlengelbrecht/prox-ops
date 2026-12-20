"""Exercise the correlation worker with synthetic indexer responses."""
import importlib.util
import json
from pathlib import Path
import re
import unittest
from unittest.mock import patch

import yaml

APP = Path(__file__).resolve().parents[2] / "kubernetes/apps/siem/wazuh/app"
spec = importlib.util.spec_from_file_location("correlation", APP / "correlation.py")
worker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(worker)


def result():
    def bucket(docs, unique):
        return {"doc_count": docs, "distinct_alerts": {"value": unique}, "missing_id": {"doc_count": 0}}

    return {"timed_out": False, "_shards": {"total": 2, "successful": 2, "failed": 0},
            "hits": {"hits": [], "total": {"value": 7, "relation": "eq"}},
            "aggregations": {"signals": {"buckets": {
                "radius_24h": bucket(3, 2), "tor_1h": bucket(4, 4), "alien_1h": bucket(0, 0)}}}}


class Correlation(unittest.TestCase):
    def test_fixed_query_and_gauges(self):
        raw = (APP / "unifi-repeat.http").read_text()
        with patch.object(worker.Path, "read_text", return_value=raw), \
                patch.object(worker.Path, "read_bytes", return_value=b"private-test"), \
                patch.object(worker.ssl, "create_default_context") as ctx, \
                patch.object(worker.http.client, "HTTPSConnection") as client:
            response = client.return_value.getresponse.return_value
            response.status = 200
            response.read.return_value = json.dumps(result()).encode()
            text = worker.collect()
            ctx.assert_called_once_with(cafile="/tls/ca.crt")
            client.assert_called_once_with("127.0.0.1", 9200, timeout=10, context=ctx.return_value)
            method, path, body, _ = client.return_value.request.call_args.args
            self.assertEqual((method, path, body), ("GET", worker.PATH, raw.split("\n", 1)[1].encode()))
            self.assertIn('distinct{signal="radius_24h"} 2\n', text)
            self.assertIn('distinct{signal="tor_1h"} 4\n', text)
            self.assertIn('distinct{signal="alien_1h"} 0\n', text)
            self.assertNotIn("private-test", text)
            response.status = 503
            with self.assertRaises(ValueError):
                worker.collect()
            self.assertEqual(client.return_value.close.call_count, 2)

    def test_incomplete_responses(self):
        for change in [{"timed_out": True}, {"terminated_early": True},
                       {"_shards": {"total": 2, "successful": 1, "failed": 0}},
                       {"_shards": {"total": 1, "successful": 0, "failed": 1}},
                       {"hits": {"hits": [], "total": {"value": 7, "relation": "gte"}}},
                       {"hits": {"hits": [], "total": {"value": 9, "relation": "eq"}}}]:
            with self.assertRaises(ValueError):
                worker.gauges(result() | change, 99)
        for value in (True, -1, "2", 1.0):
            data = result()
            data["aggregations"]["signals"]["buckets"]["tor_1h"]["distinct_alerts"]["value"] = value
            with self.assertRaises(ValueError):
                worker.gauges(data, 99)

    def test_missing_id(self):
        data = result()
        buckets = data["aggregations"]["signals"]["buckets"]
        buckets["radius_24h"]["missing_id"]["doc_count"] = 1
        text = worker.gauges(data, 99)
        self.assertIn('missing_ids{signal="radius_24h"} 1\n', text)
        self.assertNotIn('distinct{signal="radius_24h"}', text)
        self.assertIn('distinct{signal="tor_1h"} 4\n', text)
        buckets["unexpected"] = buckets.pop("alien_1h")
        with self.assertRaises(ValueError):
            worker.gauges(data, 99)

    def test_isolation_and_routing(self):
        pod = yaml.safe_load((APP / "statefulset.yaml").read_text())["spec"]["template"]["spec"]
        readers = {c["name"] for c in pod["containers"] + pod["initContainers"]
                   if any(m["name"] == "repeat-password" for m in c["volumeMounts"])}
        self.assertEqual(readers, {"security-sync", "unifi-repeat"})
        sidecar, = [c for c in pod["containers"] if c["name"] == "unifi-repeat"]
        self.assertEqual({m["name"] for m in sidecar["volumeMounts"]},
                         {"ca", "repeat-code", "repeat-password", "repeat-signals"})
        monitor, = [v for v in yaml.safe_load_all((APP / "notifications.yaml").read_text())
                    if v["kind"] == "PodMonitor"]
        drop, keep, labels = monitor["spec"]["podMetricsEndpoints"][0]["metricRelabelings"]
        self.assertEqual(drop["action"], "drop")
        self.assertTrue(re.fullmatch(drop["regex"], "node_textfile_mtime_seconds;/repeat/repeat.prom"))
        self.assertFalse(re.fullmatch(drop["regex"], "node_textfile_mtime_seconds;/signals/threat.prom"))
        for line in worker.gauges(result(), 99).splitlines():
            self.assertTrue(re.fullmatch(keep["regex"], line.split()[0].split("{")[0]))
        self.assertTrue(re.fullmatch(labels["regex"], "signal"))
        rules = yaml.safe_load((APP / "correlation.yaml").read_text())["spec"]["groups"][0]["rules"]
        self.assertEqual([r["labels"].get("pager") for r in rules if "alert" in r], ["true", "true", None])
