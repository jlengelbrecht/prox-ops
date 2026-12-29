"""Offline contract tests. No real scanner, mounts or network needed."""
import hashlib
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

import inspect_job as gate


class Contract(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        for name in ("INBOX", "AV", "REPORT", "HEARTBEAT"):
            path = root / name
            if name != "HEARTBEAT":
                path.mkdir()
            change = patch.object(gate, name, path)
            change.start()
            self.addCleanup(change.stop)
        self.payload = b"test fixture"
        digest = hashlib.sha256(self.payload).hexdigest()
        self.job = gate.INBOX / ("a" * 32 + "-" + digest + ".mp4")
        self.job.write_bytes(self.payload)
        self.target = gate.REPORT / self.job.name
        self.receipt = gate.AV / self.job.name
        self.record = dict(job=self.job.name, at=int(time.time()), av="ok",
                           bytes=len(self.payload), freshness="verified",
                           database=time.strftime("ClamAV 1.5.5/12345/%a %b %d %H:%M:%S %Y", time.gmtime()))

    def verdict(self):
        gate.cycle("combine")
        return json.loads(self.target.read_bytes())["result"]

    def test_cold_start(self):
        def waiting(seconds):
            self.assertGreater(seconds, 0)
            self.assertFalse(self.receipt.exists() or self.target.exists() or gate.HEARTBEAT.exists())

        current = self.record["database"]
        replies = [FileNotFoundError(), "ClamAV 1.5.5/12345/Sun Jan 01 00:00:00 2023",
                   current, current, "stream: OK", current]
        with patch.object(gate, "send", side_effect=replies), patch.object(gate.time, "sleep", side_effect=waiting) as sleep:
            gate.wait_for_clamd()
            self.assertEqual(sleep.call_count, 2)
            gate.cycle("av")
        self.assertEqual(json.loads(self.receipt.read_bytes())["av"], "ok")

    def test_unavailable(self):
        gate.cycle("combine")
        self.assertFalse(self.target.exists())
        with patch.object(gate, "send", side_effect=TimeoutError):
            gate.cycle("av")
        self.assertEqual(self.verdict(), "hold")

    def test_wrong_bytes(self):
        self.job.write_bytes(b"changed")
        with patch.object(gate, "antivirus") as av:
            gate.cycle("av")
            av.assert_not_called()
        self.assertEqual(self.verdict(), "hold")

    def test_nonregular(self):
        self.job.unlink()
        self.job.symlink_to(self.target)
        gate.cycle("av")
        self.assertEqual(self.verdict(), "hold")

    def test_mismatched_or_expired_receipt(self):
        with (patch.object(gate, "read", return_value=b"rules"),
              patch.object(gate, "yara", return_value="no-hit"),
              patch.object(gate, "video", return_value=True)):
            self.assertEqual(gate.assess(self.job, self.payload, self.record)["result"], "candidate")
            for change in ({"job": "other"}, {"bytes": 0}, {"at": 0}, {"at": 2**40},
                           {"freshness": "incomplete"}):
                with self.subTest(change=change), self.assertRaises(ValueError):
                    gate.assess(self.job, self.payload, self.record | change)

    def test_input_publication(self):
        partial = gate.INBOX / ".upload"
        partial.hardlink_to(self.job)
        with patch.object(gate, "antivirus", return_value={"av": "ok"}) as av:
            gate.cycle("av")
            self.assertFalse(self.receipt.exists())
            partial.unlink()
            gate.cycle("av")
            gate.cycle("av")
            av.assert_called_once_with(self.payload)

    def test_detection_survives_failed_recheck(self):
        db = self.record["database"]
        for last in (TimeoutError(), db.replace("12345", "12346")):
            with patch.object(gate, "send", side_effect=[db, "stream: control FOUND", last]):
                r = gate.antivirus(self.payload)
                self.assertEqual((r["av"], r["freshness"]), ("detected", "incomplete"))
            with patch.object(gate, "send", side_effect=[db, "stream: OK", last]):
                with self.assertRaises((TimeoutError, ValueError)):
                    gate.antivirus(self.payload)
            with (patch.object(gate, "read", return_value=b"rules"),
                  patch.object(gate, "yara", return_value="no-hit")):
                assessed = gate.assess(self.job, self.payload, self.record | r)
                self.assertEqual(assessed["result"], "quarantine")
                self.assertEqual(assessed["freshness"], "incomplete")

    def test_terminal(self):
        self.receipt.write_text(json.dumps(self.record | {"av": "detected"}))
        with patch.object(gate, "assess", side_effect=TimeoutError):
            self.assertEqual(self.verdict(), "quarantine")
        with self.assertRaises(FileExistsError):
            gate.commit(self.target, {"result": "candidate"})
        self.assertEqual(self.verdict(), "quarantine")

    def test_restart_after_link(self):
        tmp = gate.pending(self.receipt)
        tmp.write_text(json.dumps(self.record))
        self.receipt.hardlink_to(tmp)
        gate.cycle("combine")
        self.assertFalse(self.target.exists())
        with patch.object(gate, "antivirus") as av:
            gate.cycle("av")
            av.assert_not_called()
        self.assertFalse(tmp.exists())
        self.assertEqual(self.receipt.stat().st_nlink, 1)
        self.assertEqual(json.loads(self.receipt.read_bytes()), self.record)
        with patch.object(gate, "assess", return_value={"result": "hold"}):
            self.assertEqual(self.verdict(), "hold")

    def test_restart_before_link(self):
        gate.pending(self.receipt).write_bytes(b"partial")
        with patch.object(gate, "antivirus", return_value={"av": "ok"}) as av:
            gate.cycle("av")
            av.assert_called_once_with(self.payload)
        self.assertFalse(gate.pending(self.receipt).exists())
        self.assertEqual(json.loads(self.receipt.read_bytes())["av"], "ok")

    def test_unrelated_pending_name(self):
        self.target.write_bytes(b"original")
        tmp = gate.pending(self.target)
        tmp.write_bytes(b"unrelated")
        with self.assertRaises(ValueError):
            gate.recover(self.target)
        self.assertEqual(tmp.read_bytes(), b"unrelated")
        self.assertEqual(self.target.read_bytes(), b"original")

    def test_mp4_profile(self):
        def box(brand, compat=b"isom"):
            return (20).to_bytes(4, "big") + b"ftyp" + brand + bytes(4) + compat

        self.assertTrue(gate.mp4_brand(box(b"isom")))
        self.assertFalse(gate.mp4_brand(box(b"qt  ")))
        self.assertFalse(gate.mp4_brand(box(b"isom", b"qt  ")))
        self.assertFalse(gate.mp4_brand(box(b"mp42")[:-1]))
        self.assertFalse(gate.mp4_brand(b""))

    def test_limits(self):
        with patch.object(gate, "LIMIT", 0), self.assertRaises(ValueError):
            gate.cycle("av")
        self.assertFalse(gate.HEARTBEAT.exists())

    def test_stale_database(self):
        with self.assertRaises(ValueError):
            gate.fresh("ClamAV 1.5.5/10001/Mon Jan 01 00:00:00 2024")


if __name__ == "__main__":
    unittest.main()
