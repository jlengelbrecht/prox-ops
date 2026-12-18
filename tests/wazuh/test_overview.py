"""Check the native saved objects without credentials or a live cluster."""
import json
import re
import subprocess
import sys
import unittest
from pathlib import Path
from urllib.parse import unquote
from xml.etree import ElementTree

SIEM = Path(__file__).resolve().parents[2] / "kubernetes/apps/siem"
GENERATOR = SIEM / "overview/overview.py"
PREFIX = "homelab-security-overview-v1"
EXPECTED = [
    {100211}, {100212}, {100210},
    {100213, 100214, *range(100221, 100226), *range(100231, 100236)},
    {100101}, {100102},
]


def rules(vis):
    query = json.loads(vis["kibanaSavedObjectMeta"]["searchSourceJSON"])["query"]
    assert query["language"] == "lucene"
    assert re.fullmatch(r"rule\.id:\(\d+( OR \d+)*\)", query["query"])
    return {int(rule) for rule in re.findall(r"\d+", query["query"])}


class Overview(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.raw = subprocess.check_output([sys.executable, GENERATOR])
        cls.objects = [json.loads(line) for line in cls.raw.splitlines()]
        cls.vis = [o["attributes"] for o in cls.objects if o["type"] == "visualization"]
        cls.dashboard = cls.objects[-1]["attributes"]

    def test_isolated_objects(self):
        self.assertEqual(self.raw, subprocess.check_output([sys.executable, GENERATOR]))
        ids = {(o["type"], o["id"]) for o in self.objects}
        self.assertEqual(len(ids), len(self.objects))
        self.assertEqual(len(ids), 15)
        self.assertIn(("dashboard", PREFIX), ids)
        self.assertEqual(self.objects[0]["attributes"],
                         {"title": "wazuh-alerts-4.x-*", "timeFieldName": "timestamp"})
        for obj in self.objects:
            self.assertTrue(obj["id"] == PREFIX or obj["id"].startswith(PREFIX + "-"))
            if obj["type"] == "visualization":
                source = json.loads(obj["attributes"]["kibanaSavedObjectMeta"]["searchSourceJSON"])
                if source["query"]["query"]:
                    name = "kibanaSavedObjectMeta.searchSourceJSON.index"
                    self.assertEqual(source["indexRefName"], name)
                    self.assertEqual(obj["references"], [
                        {"name": name, "type": "index-pattern", "id": PREFIX + "-alerts"}
                    ])
                else:
                    self.assertEqual(json.loads(obj["attributes"]["visState"])["type"], "markdown")
                    self.assertNotIn("indexRefName", source)
                    self.assertEqual(obj["references"], [])
            for ref in obj["references"]:
                self.assertIn((ref["type"], ref["id"]), ids)
        self.assertEqual((self.dashboard["timeFrom"], self.dashboard["timeTo"]), ("now-24h", "now"))
        panels = json.loads(self.dashboard["panelsJSON"])
        self.assertCountEqual([p["panelRefName"] for p in panels],
                              [r["name"] for r in self.objects[-1]["references"]])
        cells = set()
        for panel in panels:
            g = panel["gridData"]
            for x in range(g["x"], g["x"] + g["w"]):
                self.assertIn(x, range(48))
                for y in range(g["y"], g["y"] + g["h"]):
                    self.assertNotIn((x, y), cells)
                    cells.add((x, y))

    def test_repeat_panels(self):
        self.assertEqual(len(self.vis[10:]), 3)
        for vis, (rid, suffix, window, limit) in zip(self.vis[10:], [
                ("100317", "event_class:534", "24h", 2), ("100301", "ips_list:tor", "1h", 4),
                ("100301", "ips_list:alien", "1h", 4)], strict=True):
            q = json.loads(vis["kibanaSavedObjectMeta"]["searchSourceJSON"])["query"]["query"]
            for part in ["rule.id:" + rid, "data.unifi." + suffix, 'location:"10.20.66.1"',
                         "timestamp:[now-" + window + " TO now}", "NOT _exists_:full_log",
                         "NOT _exists_:previous_output"]:
                self.assertIn(part, q)
            state = json.loads(vis["visState"])
            metric, = state["aggs"]
            self.assertEqual((metric["type"], metric["params"]["field"]), ("cardinality", "id"))
            self.assertEqual(state["params"]["metric"]["colorsRange"][1]["from"], limit)

    def test_filters_and_links(self):
        defined = set()
        for src in ("unifi_rules.xml", "kubernetes_rules.xml"):
            xml = (SIEM / "wazuh/app" / src).read_text()
            defined.update(int(r.attrib["id"]) for r in ElementTree.fromstring("<root>" + xml + "</root>").iter("rule")
                           if int(r.attrib["level"]) >= 3)
        self.assertEqual([rules(v) for v in self.vis[:6]], EXPECTED)
        selected = set.union(*EXPECTED)
        self.assertTrue(selected <= defined)
        for item, group in zip(self.vis[6:8], (EXPECTED[:3], EXPECTED[4:])):
            self.assertEqual(rules(item), set.union(*group))
            filters = json.loads(item["visState"])["aggs"][2]["params"]["filters"]
            self.assertEqual([{int(s) for s in re.findall(r"\d+", f["input"]["query"])} for f in filters], group)
        self.assertEqual(rules(self.vis[8]), selected)
        self.assertEqual(json.loads(self.vis[8]["visState"])["aggs"][-1]["params"]["field"], "timestamp")
        notes = json.loads(self.vis[9]["visState"])["params"]["markdown"]
        links = re.findall(r"\]\((/app/discover[^\s]+)\)", notes)
        self.assertEqual(len(links), 6)
        for card, link in zip(self.vis[:6], links):
            self.assertIn("index:'" + PREFIX + "-alerts'", unquote(link))
            self.assertIn("from:now-24h,to:now", link)
            query = json.loads(card["kibanaSavedObjectMeta"]["searchSourceJSON"])["query"]
            self.assertIn("query:'" + query["query"] + "'", unquote(link))


if __name__ == "__main__":
    unittest.main()
