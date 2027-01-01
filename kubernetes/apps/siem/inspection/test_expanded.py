"""Inert metadata only. No multi-GiB allocations or extraction tools."""

import json
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "intake/app"))
import decision
import whole


def encode(doc):
    return json.dumps(doc, sort_keys=True).encode()


def member(n, kind="leaf", parent=None, size=10):
    return {
        "key": f"{n:064x}",
        "digest": "f" * 64,
        "kind": kind,
        "parent": None if parent is None else f"{parent:064x}",
        "size": size,
    }


class Expanded(unittest.TestCase):
    def setUp(self):
        self.items = [
            member(1, "container"),
            member(2, "volume"),
            member(3, "container", 1),
            member(4, "leaf", 3),
        ]

    def observe(self, items):
        head = {
            "attempt": "a" * 32,
            "source": "sab",
            "category": "radarr",
            "at": 0,
            "state": whole.STATES["sab"],
            "members": items,
            "profile": "expanded",
        }
        header = encode(head)
        frozen = decision.bind(
            header.decode(), intent="c" * 64, engine="ClamAV 0.0.1", pack="b" * 64
        )
        self.args = {
            "frozen": frozen,
            "current": frozen,
            "av": [],
            "reports": [],
            "quarantined": False,
        }
        for item in items:
            job = whole.member_name(head["attempt"], item)
            obs = {"job": job, "bytes": item["size"], "binding": whole.sha(frozen)}
            self.args["av"].append((job, encode({**obs, "av": "ok"})))
            self.args["reports"].append((job, encode({**obs, "yara": "no-hit"})))
        # A coverage inventory can never be submitted as a worker job.
        with self.assertRaises(ValueError):
            whole.decode(whole.MAGIC + header + b"\n", head["source"], head["attempt"])

    def change(self, index, **updates):
        name, raw = self.args["av"][index]
        self.args["av"][index] = (name, encode(json.loads(raw) | updates))

    def check(self, *reasons, expected="hold"):
        result = decision.evaluate(None, **self.args)
        self.assertEqual(result["disposition"], expected)
        self.assertIsNone(result["expires"])
        self.assertEqual(set(result["reasons"]), {"observation-only", *reasons})
        return result

    def test_complete_inspection_and_missing_outer_volume(self):
        self.observe(self.items)
        self.check()
        self.args["av"].pop(1)
        self.check("av-incomplete", "missing-evidence")

    def test_full_yara_read_does_not_replace_antivirus(self):
        self.observe([member(1, size=2000 * 1024**2)])
        self.check()
        for n in (2000 * 1024**2 + 1, 100 * 1024**3):
            self.observe([member(1, size=n)])
            self.check("av-uncovered")

    def test_cumulative_limit_despite_scanned_leaves(self):
        self.observe(self.items)
        self.change(0, av="limit")
        self.check("av-limit")

    def test_conflicts_preserve_bound_coverage_gaps_in_either_order(self):
        for status in ("limit", "uncovered"):
            with self.subTest(status=status):
                self.observe(self.items)
                self.args["av"].append(self.args["av"][1])
                self.change(1, av=status)
                reasons = (
                    "conflicting-evidence",
                    "missing-evidence",
                    "av-incomplete",
                    "av-" + status,
                )
                result = self.check(*reasons)
                self.assertEqual(result["receipts"], len(self.items) - 1)
                self.args["av"].reverse()
                self.assertEqual(self.check(*reasons), result)

    def test_foreign_or_malformed_gap_does_not_taint_matching_observations(self):
        for invalid in ({"binding": "0" * 64}, {"bytes": 0}, {"unknown": True}):
            with self.subTest(invalid=invalid):
                self.observe(self.items)
                self.args["av"].append(self.args["av"][1])
                self.change(1, av="limit", **invalid)
                self.check("invalid-evidence")

    def test_nested_detection_survives_partial_evidence(self):
        self.observe(self.items)
        self.change(-1, av="detected")
        self.args["reports"].pop()
        self.args["current"] = None
        self.check(
            "binding-changed",
            "detection",
            "yara-incomplete",
            "missing-evidence",
            expected="quarantine",
        )

    def test_wrong_attempt_is_not_a_detection_for_this_job(self):
        self.observe(self.items)
        self.change(-1, av="detected", binding="0" * 64)
        self.check("invalid-evidence", "missing-evidence", "av-incomplete")

    def test_unknown_or_conflicting_evidence_is_incomplete(self):
        self.observe(self.items)
        self.change(0, av="unknown")
        self.check("av-incomplete")
        self.args["av"].append(self.args["av"][0])
        self.change(0, av="ok")
        self.check("conflicting-evidence", "missing-evidence", "av-incomplete")

    def test_metadata_profile_cannot_change_worker_limits(self):
        self.observe([member(1, size=100 * 1024**3)])
        head = json.loads(self.args["frozen"])["manifest"]
        del head["profile"]
        item = head["members"][0]
        del item["parent"]
        item["kind"] = "mp4"
        with self.assertRaises(ValueError):
            decision.bind(
                encode(head).decode(),
                intent="c" * 64,
                engine="ClamAV 0.0.1",
                pack="b" * 64,
            )

    def test_fresh_worker_header_rejects_expanded_profile_alone(self):
        self.observe([member(1, size=whole.MAX + 1)])
        head = json.loads(self.args["frozen"])["manifest"]
        head["at"] = int(time.time())
        del head["members"][0]["parent"]
        head["members"][0]["kind"] = "bin"

        def decode():
            return whole.decode(
                whole.MAGIC + encode(head) + b"\n", head["source"], head["attempt"]
            )

        with self.assertRaises(ValueError):
            decode()
        del head["profile"]
        self.assertEqual(decode()[1], {})

    def test_missing_container_and_invalid_order(self):
        self.observe(self.items[:-1])
        self.check("incomplete-tree")
        self.observe(list(reversed(self.items)))
        self.check("invalid-tree")

    def test_global_tree_limits(self):
        self.observe(
            [member(1, "container"), *[member(n, parent=1) for n in range(2, 35)]]
        )
        self.check("expansion-limit")
        self.observe(
            [
                member(1, "container"),
                member(2, parent=1, size=2**31),
                member(3, parent=1, size=2**31),
            ]
        )
        self.check("expansion-limit", "av-uncovered")
        self.observe(
            [
                member(0, "container"),
                *[member(i, "container", i - 1) for i in range(1, 6)],
                member(6, parent=5),
            ]
        )
        self.check("expansion-limit")


if __name__ == "__main__":
    unittest.main()
