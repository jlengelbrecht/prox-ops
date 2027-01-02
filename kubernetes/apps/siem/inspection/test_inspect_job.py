"""Offline contract tests. No real scanner, mounts or network needed."""
import hashlib
import json
import os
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

    def age_scan(self, number, age):
        path = gate.AV / gate.ATTEMPTS / f"{self.job.name}.{number}"
        now = time.time()
        os.utime(path, (now - age, now - age))

    def test_unavailable(self):
        with patch.object(gate, "send", side_effect=TimeoutError) as send:
            for attempt in (1, 2, 3):
                gate.cycle("av")
                gate.cycle("av")
                self.assertEqual(send.call_count, attempt)
                if attempt < 3:
                    gate.cycle("combine")
                    self.assertFalse(self.receipt.exists() or self.target.exists())
                    self.age_scan(attempt, 100)
        self.assertEqual(self.verdict(), "hold")
        for path in (self.receipt, self.target):
            self.assertTrue(gate.is_retry_hold(json.loads(path.read_bytes())))
        with patch.object(gate, "antivirus") as scan:
            gate.cycle("av")
            scan.assert_not_called()

    def test_partial_reply_deadline_is_retryable(self):
        with (patch.object(gate.socket, "socket") as connection,
              patch.object(time, "monotonic", side_effect=[0, 1, 136])):
            sock = connection.return_value.__enter__.return_value
            sock.recv.return_value = b"partial"
            gate.process(self.job, "av")
            sock.recv.assert_called_once()
        self.assertFalse(self.receipt.exists())
        self.age_scan(1, 50)
        db = self.record["database"]
        with patch.object(gate, "send", side_effect=[db, "stream: OK", db]):
            gate.process(self.job, "av")
        self.assertEqual(json.loads(self.receipt.read_bytes())["av"], "ok")

    def test_terminator_uses_remaining_deadline(self):
        with (patch.object(gate.socket, "socket") as connection,
              patch.object(time, "monotonic", side_effect=[0, 1, 135])):
            with self.assertRaises(TimeoutError):
                gate.send(b"zINSTREAM\0", self.payload)
            self.assertEqual(connection.return_value.__enter__.return_value.sendall.call_count, 2)

    def test_socket_eof_is_a_transport_error(self):
        with patch.object(gate.socket, "socket") as connection:
            connection.return_value.__enter__.return_value.recv.return_value = b""
            with self.assertRaises(ConnectionError):
                gate.send(b"zVERSION\0")

    def test_incomplete_verdict_survives_failed_recheck(self):
        db = self.record["database"]
        replies = [db, "stream: Encrypted FOUND", ConnectionResetError()]
        with patch.object(gate, "send", side_effect=replies):
            gate.cycle("av")
        self.assertEqual(json.loads(self.receipt.read_bytes())["av"], "incomplete")

    def test_interrupted_stream_retries_on_fresh_database(self):
        db = self.record["database"]
        with patch.object(gate, "send", side_effect=[db, ConnectionResetError()]):
            gate.cycle("av")
        self.age_scan(1, 50)
        with patch.object(gate, "send", side_effect=[db, "stream: control FOUND", db]):
            gate.cycle("av")
        self.assertEqual(json.loads(self.receipt.read_bytes())["av"], "detected")
        self.assertEqual(self.verdict(), "quarantine")
        self.assertEqual(len(list((gate.AV / gate.ATTEMPTS).iterdir())), 2)

    def test_restart_spends_slot_and_revalidates_bytes(self):
        self.assertEqual(gate.reserve_scan(self.job, {}), 1)
        self.age_scan(1, 50)
        self.job.write_bytes(b"changed")
        with patch.object(gate, "antivirus") as scan:
            gate.cycle("av")
            scan.assert_not_called()
        self.assertEqual(self.verdict(), "hold")
        self.assertNotIn("reason", json.loads(self.receipt.read_bytes()))

    def test_abandoned_attempts_are_bounded(self):
        for i in (1, 2, 3):
            self.assertEqual(gate.reserve_scan(self.job, {}), i)
            self.age_scan(i, 100)
        first = (gate.AV / gate.ATTEMPTS / f"{self.job.name}.1").stat()
        with patch.object(gate, "antivirus") as scan:
            gate.cycle("av")
            scan.assert_not_called()
        self.assertEqual(self.verdict(), "hold")
        self.assertEqual(json.loads(self.receipt.read_bytes())["at"], int(first.st_mtime))
        self.assertTrue(gate.is_retry_hold(json.loads(self.target.read_bytes())))

    def test_delayed_combination_keeps_exhaustion_only_for_matching_receipt(self):
        start = self.record["at"]
        hold = {"job": self.job.name, "at": start, "bytes": len(self.payload),
                "result": "hold", "reason": "retry-exhausted"}
        self.receipt.write_text(json.dumps(hold))
        now = start + gate.TTL + 1
        with patch.object(time, "time", return_value=now):
            self.assertEqual(self.verdict(), "hold")
            self.assertEqual(json.loads(self.target.read_bytes()), hold | {"at": now})
            for change in ({"job": "other"}, {"bytes": 1}, {"at": now + 1}):
                with self.subTest(change=change), self.assertRaises(ValueError):
                    gate.assess(self.job, self.payload, hold | change)
            with self.assertRaises(ValueError):
                gate.assess(self.job, self.payload, self.record)

    def test_expired_spent_budget_survives_downtime_without_upload(self):
        start = self.record["at"]
        with patch.object(time, "time") as clock, patch.object(gate, "antivirus") as scan:
            for slot, delay in enumerate((0, 45, 135), start=1):
                clock.return_value = start + delay
                self.assertEqual(gate.reserve_scan(self.job, {}), slot)
            clock.return_value = start + gate.TTL + 1
            gate.cycle("av")
            scan.assert_not_called()
            self.assertEqual(self.verdict(), "hold")
        receipt = json.loads(self.receipt.read_bytes())
        self.assertEqual(receipt["at"], start)
        self.assertTrue(gate.is_retry_hold(receipt))
        self.assertTrue(gate.is_retry_hold(json.loads(self.target.read_bytes())))

    def test_last_slot_non_transport_failure_is_not_exhaustion(self):
        with patch.object(gate, "antivirus", side_effect=[TimeoutError, TimeoutError, ValueError]):
            for i in (1, 2):
                gate.cycle("av")
                self.age_scan(i, 100)
            gate.cycle("av")
        self.assertEqual(self.verdict(), "hold")
        for path in (self.receipt, self.target):
            self.assertNotIn("reason", json.loads(path.read_bytes()))

    def test_expired_retry_and_unsafe_marker(self):
        self.assertEqual(gate.reserve_scan(self.job, {}), 1)
        self.age_scan(1, gate.TTL + 1)
        with self.assertRaises(ValueError):
            gate.reserve_scan(self.job, {})
        marker = gate.AV / gate.ATTEMPTS / f"{self.job.name}.1"
        marker.unlink()
        marker.symlink_to(self.job)
        with self.assertRaises(ValueError):
            gate.reserve_scan(self.job, {})

    def test_no_retry_of_scanner_limit(self):
        db = self.record["database"]
        with patch.object(gate, "send", side_effect=[db, "stream: Limits.Exceeded FOUND", db]):
            gate.cycle("av")
        self.assertEqual(json.loads(self.receipt.read_bytes())["av"], "incomplete")
        self.age_scan(1, 50)
        with patch.object(gate, "antivirus") as scan:
            gate.cycle("av")
            scan.assert_not_called()

    def test_restart_preserves_unpublished_positive(self):
        gate.pending(self.receipt).write_text(json.dumps(self.record | {"av": "detected"}))
        with patch.object(gate, "antivirus") as scan:
            gate.cycle("av")
            scan.assert_not_called()
        self.assertEqual(self.verdict(), "quarantine")
        self.assertFalse(gate.pending(self.receipt).exists())

    def test_recovery_sync_failure_retains_pending_positive(self):
        pending = gate.pending(self.receipt)
        raw = json.dumps(self.record | {"av": "detected"}).encode()
        pending.write_bytes(raw)
        pending.chmod(0o600)
        with patch.object(os, "fsync", side_effect=OSError("sync failed")):
            with self.assertRaises(OSError):
                gate.recover(self.receipt)
        self.assertFalse(self.receipt.exists())
        self.assertEqual(pending.read_bytes(), raw)
        gate.recover(self.receipt)
        self.assertEqual(self.receipt.read_bytes(), raw)
        self.assertEqual(self.receipt.stat().st_mode & 0o777, 0o644)
        self.assertFalse(pending.exists())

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
