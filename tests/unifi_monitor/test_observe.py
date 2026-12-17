import importlib.util
import json
import re
import unittest
from pathlib import Path

SIEM = Path(__file__).resolve().parents[2] / "kubernetes/apps/siem"
SPEC = importlib.util.spec_from_file_location("observe", SIEM / "unifi-monitor/app/observe.py")
observer = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(observer)


class MonitorTests(unittest.TestCase):
    def setUp(self):
        observer.seen = dict.fromkeys(observer.SENDERS, 0)
        self.ip = next(iter(observer.SENDERS))
        self.flow = {"time": "2026-12-17T22:57:10.585Z", "IP": {"source": self.ip},
                     "destination": {"namespace": "siem", "pod_name": "wazuh-core-0"},
                     "l4": {"UDP": {"destination_port": 5514}}, "verdict": "FORWARDED"}
        self.now = 1797548240

    def test_source_boundary(self):
        manifest = (SIEM / "wazuh/app/syslog.yaml").read_text().split("  selector:", 1)[0]
        self.assertEqual(set(re.findall(r"([0-9.]+)/32", manifest)), set(observer.SENDERS))
        self.assertEqual(len(set(observer.SENDERS.values())), 15)
        self.assertEqual(json.loads(observer.COMMAND[observer.COMMAND.index("--allowlist") + 1]),
                         observer.FILTER)

    def test_only_matching_flows_advance(self):
        for override in ({"IP": {"source": "192.0.2.1"}}, {"verdict": "DROPPED"},
                         {"destination": {"namespace": "siem", "pod_name": "wazuh-core-01"}},
                         {"destination": {"namespace": "other", "pod_name": "wazuh-core-0"}},
                         {"l4": {"TCP": {"destination_port": 5514}}},
                         {"l4": {"UDP": {"destination_port": 514}}}):
            observer.update({"flow": self.flow | override}, self.now)
        self.assertFalse(any(observer.seen.values()))
        observer.update({"flow": self.flow}, self.now)
        self.assertEqual(observer.seen[self.ip], 1797548230)
        observer.update({"flow": self.flow | {"time": "2026-12-17T22:56:10Z"}}, self.now)
        self.assertEqual(observer.seen[self.ip], 1797548230)
        with self.assertRaises(ValueError):
            observer.update({"flow": self.flow}, self.now - 60)

    def test_fixed_cardinality_without_addresses_or_event_data(self):
        observer.update({"flow": self.flow | {"Summary": "private"}}, self.now)
        metrics = observer.metrics().decode()
        self.assertEqual(metrics.count('device="'), 15)
        self.assertNotIn("private", metrics)
        self.assertNotIn(self.ip, metrics)
        self.assertEqual(metrics.count(" 0\n"), 15)
