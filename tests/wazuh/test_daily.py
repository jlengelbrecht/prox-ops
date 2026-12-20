"""The daily reader may export only a complete fixed UTC-day snapshot."""
from datetime import datetime, timedelta
from pathlib import Path
import re
import runpy
import unittest

import yaml

APP = Path(__file__).resolve().parents[2] / "kubernetes/apps/siem/wazuh/app"
daily = runpy.run_path(str(APP / "daily.py"))
NOW = datetime.fromisoformat("2026-12-19T13:00:00+00:00")


def response():
    buckets = {r: {"doc_count": 1} for r in daily["RULES"]}
    return {"_shards": {"total": 2, "successful": 2, "failed": 0}, "timed_out": False,
            "hits": {"total": {"relation": "eq", "value": 9}, "hits": []},
            "aggregations": {"selected": {"buckets": buckets}}}


class Daily(unittest.TestCase):
    def test_schedule(self):
        for day, hour in [("2026-03-08", 12), ("2026-11-01", 13), ("2026-07-01", 12)]:
            now = datetime.fromisoformat(f"{day}T{hour}:00:00+00:00")
            end, scheduled = daily["window"](now)
            self.assertEqual(scheduled, now)
            self.assertEqual(end, now.replace(hour=0))
            self.assertTrue(daily["due"](now - timedelta(seconds=1), now))
            self.assertFalse(daily["due"](now, now + timedelta(minutes=5)))
        q = daily["query"](daily["window"](NOW)[0])
        self.assertEqual(q["query"]["range"]["timestamp"], {
            "gte": "2026-12-18T00:00:00+00:00", "lt": "2026-12-19T00:00:00+00:00"})
        self.assertEqual(q["size"], 0)
        self.assertFalse(q["_source"])

    def test_incomplete(self):
        for mutate in (lambda r: r.update(timed_out=True),
                       lambda r: r["_shards"].update(successful=1),
                       lambda r: r["hits"]["total"].update(relation="gte"),
                       lambda r: r["hits"]["total"].update(value=7),
                       lambda r: r["hits"].update(hits=[{}]),
                       lambda r: r["aggregations"]["selected"]["buckets"].pop("100211"),
                       lambda r: r["aggregations"]["selected"]["buckets"]["100211"].update(doc_count=True)):
            r = response()
            mutate(r)
            with self.assertRaises(ValueError):
                daily["render"](r, NOW)

    def test_boundary(self):
        pod = yaml.safe_load((APP / "statefulset.yaml").read_text())["spec"]["template"]["spec"]
        readers = {c["name"] for c in pod["containers"] + pod["initContainers"]
                   if any(m["name"] == "daily-password" for m in c["volumeMounts"])}
        self.assertEqual(readers, {"security-sync", "daily-summary"})
        worker, = [c for c in pod["containers"] if c["name"] == "daily-summary"]
        self.assertEqual({m["name"] for m in worker["volumeMounts"]},
                         {"ca", "daily-code", "daily-password", "daily-signals"})
        monitor, = [v for v in yaml.safe_load_all((APP / "notifications.yaml").read_text())
                    if v["kind"] == "PodMonitor"]
        drop, keep, _ = monitor["spec"]["podMetricsEndpoints"][0]["metricRelabelings"]
        self.assertTrue(re.fullmatch(drop["regex"], "node_textfile_mtime_seconds;/daily/daily.prom"))
        lines = daily["render"](response(), NOW).splitlines()
        self.assertEqual(len(lines), 12)
        for line in lines:
            self.assertTrue(re.fullmatch(keep["regex"], line.split()[0].split("{")[0]))
        config = APP.parents[2] / "observability/kube-prometheus-stack/app/alertmanager-externalsecret.yaml"
        raw = yaml.safe_load(config.read_text())["spec"]["target"]["template"]["data"]["alertmanager.yaml"]
        am = yaml.safe_load(raw.replace("{{`", "").replace("`}}", ""))
        route, = [r for r in am["route"]["routes"] if r["receiver"] == "wazuh-daily"]
        receiver, = [r for r in am["receivers"] if r["name"] == "wazuh-daily"]
        self.assertEqual(set(receiver), {"name", "discord_configs"})
        self.assertFalse(receiver["discord_configs"][0]["send_resolved"])
        self.assertFalse(route.get("continue"))
        self.assertIn("report_day", route["group_by"])
        self.assertIn('severity = "info"', route["matchers"])
