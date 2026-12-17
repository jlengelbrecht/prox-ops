import importlib.util
import json
import re
import unittest
from unittest.mock import patch
from pathlib import Path

SIEM = Path(__file__).resolve().parents[2] / "kubernetes/apps/siem"
SPEC = importlib.util.spec_from_file_location("observe", SIEM / "unifi-monitor/app/observe.py")
observer = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(observer)


class MonitorTests(unittest.TestCase):
    def setUp(self):
        observer.last_success = 0
        observer.peers = frozenset()
        observer.seen = dict.fromkeys(observer.SENDERS, 0)
        self.ip = next(iter(observer.SENDERS))
        self.flow = {"time": "2026-12-17T22:57:10.585Z", "IP": {"source": self.ip},
                     "destination": {"namespace": "siem", "pod_name": "wazuh-core-0"},
                     "l4": {"UDP": {"destination_port": 5514}}, "verdict": "FORWARDED"}
        self.now = 1797548240

    def test_peer_snapshot_includes_only_connected_nodes(self):
        self.assertEqual(observer.connected_nodes([]), set())
        self.assertEqual(observer.connected_nodes([
            {"name": "default/worker-a", "state": "NODE_CONNECTED"}, {"name": "worker-b", "state": "NODE_UNAVAILABLE"},
            {"name": "worker-c", "state": "NODE_ERROR"}, {"name": "worker-d", "state": True},
            {"name": "other/node with spaces", "state": "NODE_CONNECTED"}]), {"worker-a"})

    def test_empty_scan_uses_current_relay_peers(self):
        with patch.object(observer.subprocess, "Popen") as start, patch.object(observer.subprocess, "run") as listing:
            start.return_value.__enter__.return_value.stdout = []
            start.return_value.__enter__.return_value.wait.return_value = 0
            listing.return_value.stdout = b'[{"name":"worker-a","state":"NODE_CONNECTED"}]'
            observer.scan()
            self.assertGreater(observer.last_success, 0)
            self.assertIn('relay_node="worker-a"', observer.metrics().decode())
            self.assertFalse(any(observer.seen.values()))
            listing.return_value.stdout = b'[]'
            observer.scan()
            self.assertNotIn('relay_node=', observer.metrics().decode())

    def test_connected_peer_with_a_query_error_is_not_healthy(self):
        with patch.object(observer.subprocess, "Popen") as start, patch.object(observer.subprocess, "run") as listing:
            child = start.return_value.__enter__.return_value
            child.wait.return_value = 0
            listing.return_value.stdout = json.dumps([
                {"name": "worker-a", "state": "NODE_CONNECTED"},
                {"name": "worker-b", "state": "NODE_CONNECTED"}])
            for failed, healthy in [("worker-a", "worker-b"), ("worker-b", "worker-a")]:
                child.stdout = [json.dumps({"node_status": {"state_change": "NODE_ERROR",
                                                           "node_names": ["default/" + failed]}})]
                observer.scan()
                self.assertEqual(start.call_args.kwargs["stderr"], observer.subprocess.STDOUT)
                self.assertEqual(observer.peers, {healthy})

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
