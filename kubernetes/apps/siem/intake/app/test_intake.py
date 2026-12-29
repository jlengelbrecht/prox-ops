"""Offline synthetic adapter, descriptor, state and containment tests."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import intake
import sources


class TestIntake(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.enterContext(patch.object(intake, "ROOT", root))
        for name in ("inbox", "q", "sab", "state"):
            (root / name).mkdir()
        self.root = root
        self.db = intake.ledger()
        self.addCleanup(self.db.close)
        self.data = b"synthetic"
        self.src = root / "sample.mp4"
        self.src.write_bytes(self.data)
        self.row = dict(hash="id", state="stoppedUP", progress=1, amount_left=0, uploaded=0,
                        size=len(self.data), category="tv-sonarr", content_path=str(self.src))
        self.files = [dict(name=self.src.name, priority=1, progress=1, size=len(self.data))]
        self.events = []
        self.dir = root / "NZB" / "Complete" / "sonarr" / "batch"
        self.dir.mkdir(parents=True)
        (self.dir / "copy.bin").write_bytes(self.data)
        self.history = dict(nzo_id="item", category="sonarr", status="Completed", storage=str(self.dir))

    def torrent(self):
        def status(identity):
            self.events.append("check")
            return self.row
        return sources.torrent(self.root, self.root / "q", "a"*32, "id", status,
                               lambda _: self.files, lambda _: self.events.append("stop"))

    def sab(self, active=False):
        return sources.usenet(self.root, self.root / "sab", "a"*32, "item",
                              lambda _: self.history, lambda _: active)

    def cycle(self):
        intake.cycle(self.db)
        return list((self.root / "inbox").iterdir())

    def test_two_sources(self):
        q, sab = self.torrent(), self.sab()
        self.assertEqual(self.events, ["stop", "check", "check", "check"])
        output = self.cycle()
        self.assertCountEqual([p.name for p in output], [q+"-"+sources.sha(self.data)+".mp4",
                                                       sab+"-"+sources.sha(self.data)+".bin"])
        self.assertTrue(all(p.read_bytes() == self.data and p.stat().st_nlink == 1 for p in output))

    def test_replay_after_restart(self):
        self.torrent()
        job, = self.cycle()
        job.unlink()
        self.db.close()
        self.db = intake.ledger()
        self.addCleanup(self.db.close)
        self.assertEqual(self.cycle(), [])

    def test_crash(self):
        self.torrent()
        with patch.object(intake, "commit", side_effect=OSError), self.assertRaises(OSError):
            self.cycle()
        with self.assertRaises(ValueError):
            self.cycle()
        self.assertFalse(list((self.root / "inbox").iterdir()))

    def test_active(self):
        self.row["state"] = "uploading"
        with patch("time.sleep"), self.assertRaises(TimeoutError):
            self.torrent()
        self.assertEqual(self.cycle(), [])

    def test_reject_partial_and_uploaded(self):
        for key, value in (("amount_left", 1), ("uploaded", 1), ("progress", 0.3),
                           ("category", ""), ("size", 22), ("hash", "unexpected")):
            with self.subTest(key=key), patch.dict(self.row, {key: value}), self.assertRaises(ValueError):
                self.torrent()
        self.assertEqual(self.cycle(), [])

    def test_whole_job_only(self):
        self.files.append(self.files[0])
        (self.dir / ".other").touch()
        for fn in (self.torrent, self.sab):
            with self.assertRaises(ValueError):
                fn()
        self.assertEqual(self.cycle(), [])

    def test_still_unpacking(self):
        with self.assertRaises(ValueError):
            self.sab(True)
        self.history["status"] = "Extracting"
        with self.assertRaises(ValueError):
            self.sab()

    def test_history_reports_member(self):
        self.history["storage"] = str(self.dir / "copy.bin")
        (self.dir / "extra").touch()
        with self.assertRaises(ValueError):
            self.sab()
        (self.dir / "extra").unlink()
        self.sab()
        self.assertEqual(len(self.cycle()), 1)

    def test_directory_link(self):
        real = self.dir.rename(self.dir.with_name("real"))
        self.dir.symlink_to(real)
        with self.assertRaises(ValueError):
            self.sab()

    def test_source_types(self):
        self.src.unlink()
        self.src.symlink_to(self.dir / "copy.bin")
        with self.assertRaises(ValueError):
            self.torrent()
        self.src.unlink()
        os.mkfifo(self.src)
        with self.assertRaises(ValueError):
            self.torrent()
        self.src.unlink()
        self.src.hardlink_to(self.dir / "copy.bin")
        with self.assertRaises(ValueError):
            self.torrent()

    def test_tamper_is_terminal(self):
        drop = self.root / "q" / self.torrent()
        before = drop.read_bytes()
        drop.write_bytes(before[:-1] + b"?")
        self.assertEqual(self.cycle(), [])
        drop.write_bytes(before)
        self.assertEqual(self.cycle(), [])
        self.assertEqual(self.db.execute("SELECT outcome FROM intake").fetchone(), ("hold",))

    def test_oversized_timestamp_is_terminal(self):
        key = self.torrent()
        path = self.root / "q" / key
        header, data = path.read_bytes().split(b"\n", 1)
        raw = json.dumps(json.loads(header) | {"at": 10**400}, sort_keys=True).encode()
        path.write_bytes(raw + b"\n" + data)
        self.sab()
        self.assertEqual(len(self.cycle()), 1)
        self.assertEqual(self.db.execute("SELECT outcome FROM intake WHERE attempt=?", (key,)).fetchone(),
                         ("hold",))

    def test_pending_limit_and_retained_envelopes(self):
        for i in range(17):
            key = sources.submit(self.root / "q", "q", "a"*32, str(i), "radarr", self.src, self.data)
        with self.assertRaises(ValueError):
            self.cycle()
        self.assertFalse(list((self.root / "inbox").iterdir()))
        (self.root / "q" / key).unlink()
        batch = self.cycle()
        self.assertEqual(len(batch), 16)
        for p in batch:
            p.unlink()
        self.sab()
        new, = self.cycle()
        self.assertEqual(self.cycle(), [new])

    def test_intake_clock_boundaries(self):
        key = self.torrent()
        header, data = (self.root / "q" / key).read_bytes().split(b"\n", 1)
        with patch("time.time", return_value=10000):
            for offset in (-900, -899, 0, 5, 6):
                raw = json.dumps(json.loads(header) | {"at": 10000 + offset}, sort_keys=True).encode()
                with self.subTest(offset=offset):
                    envelope = raw + b"\n" + data
                    if offset in (-900, 6):
                        with self.assertRaises(ValueError):
                            intake.decode(envelope, "q", key)
                    else:
                        self.assertEqual(intake.decode(envelope, "q", key)[1], data)

    def test_invalid_fields(self):
        job = self.torrent()
        header, data = (self.root / "q" / job).read_bytes().split(b"\n", 1)
        for field, value in (("count", True), ("source", "sab"), ("state", "unknown"),
                             ("kind", "../x"), ("at", 1), ("at", 2**40), ("size", False)):
            raw = json.dumps(json.loads(header) | {field: value}, sort_keys=True).encode() + b"\n" + data
            with self.subTest(field=field), self.assertRaises(ValueError):
                intake.decode(raw, "q", job)

    def test_upload_in_progress(self):
        path = self.root / "q" / self.torrent()
        tmp = path.with_name(".pending")
        tmp.hardlink_to(path)
        self.assertEqual(self.cycle(), [])
        tmp.unlink()
        self.assertEqual(len(self.cycle()), 1)

    def test_over_limit(self):
        with self.src.open("wb") as f:
            f.truncate(sources.MAX + 1)
        with self.assertRaises(ValueError):
            self.torrent()
        self.assertEqual(self.cycle(), [])


if __name__ == "__main__":
    unittest.main()
