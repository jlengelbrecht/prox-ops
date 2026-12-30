"""Offline synthetic job contract and group veto tests."""
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

import intake
import whole


class TestWhole(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.enterContext(patch.object(intake, "ROOT", self.root))
        for p in ("state", "inbox", "q", "sab", "job/sub"):
            (self.root / p).mkdir(parents=True)
        self.db = intake.ledger()
        self.addCleanup(self.db.close)
        self.job = self.root / "job"
        self.a = self.job / "a.mp4"
        self.b = self.job / "sub/b.mp4"
        self.a.write_bytes(b"one")
        self.b.write_bytes(b"two")
        self.row = dict(state="stoppedUP", hash="x", progress=1, amount_left=0, uploaded=0,
                        content_path=str(self.job), category="radarr", size=6)
        self.files = [dict(name="job/"+n, progress=1, priority=1, size=3)
                      for n in ("a.mp4", "sub/b.mp4")]

    def submit(self):
        return whole.torrent(self.root, self.root / "q", "a"*32, "x", lambda _: self.row,
                             lambda _: self.files, lambda _: None)

    def cycle(self):
        intake.cycle(self.db)
        return list((self.root / "inbox").iterdir())

    def test_full_set_and_replay(self):
        key = self.submit()
        jobs = self.cycle()
        self.assertCountEqual([p.read_bytes() for p in jobs], [b"one", b"two"])
        manifest, = self.db.execute("SELECT manifest FROM batches WHERE attempt=?", (key,)).fetchone()
        self.assertNotIn("a.mp4", manifest)
        for p in jobs:
            p.unlink()
        self.assertEqual(self.cycle(), [])

    def test_oversize_holds_every_member(self):
        with patch.object(whole, "MAX", 2):
            key = self.submit()
            raw = (self.root / "q" / key).read_bytes()
            self.assertTrue(raw.endswith(b"}\n"))
            self.assertEqual(self.cycle(), [])
            self.assertEqual(self.db.execute("SELECT outcome FROM intake").fetchone(), ("hold",))
            self.assertIn(whole.sha(b"two"), self.db.execute("SELECT manifest FROM batches").fetchone()[0])

    def test_aggregate_limit(self):
        with patch.object(whole, "BATCH", 5):
            self.submit()
            self.assertEqual(self.cycle(), [])

    def test_bad_last_member(self):
        p = self.root / "q" / self.submit()
        raw = p.read_bytes()
        p.write_bytes(raw[:-1] + b"?")
        self.assertEqual(self.cycle(), [])
        p.write_bytes(raw)
        self.assertEqual(self.cycle(), [])

    def test_duplicate_member(self):
        p = self.root / "q" / self.submit()
        head, body = p.read_bytes()[len(whole.MAGIC):].split(b"\n", 1)
        rec = json.loads(head)
        rec["members"][1]["key"] = rec["members"][0]["key"]
        p.write_bytes(whole.MAGIC + json.dumps(rec, sort_keys=True).encode() + b"\n" + body)
        self.assertEqual(self.cycle(), [])

    def test_crash_blocks_partial_replay(self):
        self.submit()
        with patch("intake.commit", side_effect=[None, OSError]), self.assertRaises(OSError):
            self.cycle()
        with self.assertRaises(ValueError):
            self.cycle()
        self.assertEqual(self.db.execute("SELECT count(*) FROM intake WHERE outcome='reserved'").fetchone(), (3,))

    def test_incomplete_torrent(self):
        for changes in (dict(progress=0), dict(priority=0), dict(name="job/extra")):
            with patch.dict(self.files[1], changes), self.assertRaises(ValueError):
                self.submit()
        with self.assertRaises(ValueError):
            self.row["uploaded"] = 1
            self.submit()

    def test_unexpected_sibling_and_link(self):
        extra = self.job / "extra"
        extra.touch()
        with self.assertRaises(ValueError):
            self.submit()
        extra.unlink()
        self.b.unlink()
        self.b.symlink_to(self.a)
        with self.assertRaises(ValueError):
            self.submit()
        self.b.unlink()
        os.link(self.a, self.b)
        with self.assertRaises(ValueError):
            self.submit()

    def test_queued_and_complete_usenet(self):
        dest = self.root / "NZB/Complete/sonarr/job"
        dest.parent.mkdir(parents=True)
        self.job.rename(dest)
        row = dict(nzo_id="id", status="Completed", category="sonarr", storage=str(dest))
        args = self.root, self.root/"sab", "b"*32, "id", lambda _: row
        with self.assertRaises(ValueError):
            whole.usenet(*args, lambda _: True)
        whole.usenet(*args, lambda _: False)
        self.assertEqual(len(self.cycle()), 2)

    def test_no_partial_delivery(self):
        key = self.submit()
        header, jobs = whole.decode((self.root / "q" / key).read_bytes(), "q", key)
        frozen = json.loads(header)
        copies = {k: (v, time.time()+60) for k, v in jobs.items()}
        dest = self.root / "handoff"
        dest.mkdir()
        with self.assertRaises(ValueError):
            whole.deliver(dest, frozen, {})
        self.assertEqual(list(dest.iterdir()), [])
        expired = dict(copies)
        expired[list(jobs)[-1]] = (b"bad", 1)
        with self.assertRaises(ValueError):
            whole.deliver(dest, frozen, expired)
        self.assertFalse((dest / key / "ready").exists())
        with self.assertRaises(FileExistsError):
            whole.deliver(dest, frozen, copies)
        whole.deliver(self.root, frozen, copies)
        self.assertCountEqual([p.read_bytes() for p in (self.root/key/"ready").iterdir()], [b"one", b"two"])

    def test_group_veto(self):
        key = self.submit()
        manifest, jobs = whole.decode((self.root / "q" / key).read_bytes(), "q", key)
        frozen = json.loads(manifest)
        reports = {k: dict(job=k, bytes=3, pack="pack", freshness="verified", av="ok",
                           yara="no-hit", media="valid", result="candidate", at=0, expires=time.time()+60)
                   for k in jobs}
        self.assertTrue(whole.eligible(frozen, frozen, reports, "pack"))
        for bad in (dict(result="hold"), dict(av="detected"), dict(expires=1), dict(yara="review")):
            with patch.dict(next(iter(reports.values())), bad):
                self.assertFalse(whole.eligible(frozen, frozen, reports, "pack"))
        with self.assertRaises(ValueError):
            whole.eligible(frozen, frozen, {}, "pack")
        self.b.write_bytes(b"new")
        with self.assertRaises(ValueError):
            whole.eligible(frozen, frozen | dict(members=whole.snapshot(self.root, ("job",))[0]),
                           reports, "pack")


if __name__ == "__main__":
    unittest.main()
