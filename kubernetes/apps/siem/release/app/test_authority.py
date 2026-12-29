"""Synthetic filesystem and SQLite tests. No cluster or downloads."""
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "inspection"))
import authority as a


class Release(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        for v in ("inbox", "av", "reports", "requests", "outbox", "state"):
            (root / v).mkdir()
        self.enterContext(patch.object(a, "ROOT", root))
        owned = a.owned
        self.enterContext(patch.object(a, "owned", lambda p, n, uid: owned(p, n, os.getuid())))
        self.db = a.ledger()
        self.addCleanup(self.db.close)
        self.data = bytes.fromhex("000000106674797069736f6d00000000")
        self.job = "a"*32 + "-" + hashlib.sha256(self.data).hexdigest() + ".mp4"
        self.src = root / "inbox" / self.job
        self.src.write_bytes(self.data)
        self.src.chmod(0o644)
        self.out = root / "outbox" / self.job
        now = a.clock()
        stamp = time.strftime("%a %b %d %H:%M:%S %Y", time.gmtime())
        av = dict(job=self.job, at=now, bytes=len(self.data), av="ok", freshness="verified",
                  database="ClamAV 1.5.5/12345/" + stamp)
        self.write("av", av)
        self.write("reports", dict(av, expires=now+a.TTL, result="candidate", pack=a.PACK,
                                   media="valid", yara="no-hit"))
        self.write("requests", dict(job=self.job, route="q", policy=a.POLICY, until=now+240, action="release"))

    def write(self, folder, record):
        p = a.ROOT / folder / self.job
        p.write_text(json.dumps(record))
        p.chmod(0o644)

    def change(self, folder, **fields):
        self.write(folder, json.loads((a.ROOT / folder / self.job).read_bytes()) | fields)

    def result(self):
        a.cycle(self.db)
        return self.db.execute("SELECT outcome, isolated FROM decisions").fetchall()

    def test_no_intent(self):
        (a.ROOT / "requests" / self.job).unlink()
        self.assertEqual(self.result(), [])
        self.assertFalse(self.out.exists())

    def test_once_even_after_deletion_and_restart(self):
        self.assertEqual(self.result(), [("issued", None)])
        header, payload = self.out.read_bytes().split(b"\n", 1)
        self.assertEqual(json.loads(header)["route"], "q")
        self.assertEqual(payload, self.data)
        self.assertNotEqual(self.src.stat().st_ino, self.out.stat().st_ino)
        self.out.unlink()
        self.db.close()
        self.db = a.ledger()
        self.addCleanup(self.db.close)
        self.assertEqual(self.result(), [("issued", None)])
        self.assertFalse(self.out.exists())

    def test_quarantine(self):
        self.change("av", av="detected")
        (a.ROOT / "reports" / self.job).unlink()
        self.assertEqual(self.result(), [("quarantine", self.data)])
        self.src.unlink()
        self.assertEqual(self.result(), [("quarantine", self.data)])
        self.assertFalse(self.out.exists())

    def test_changed(self):
        self.src.write_bytes(self.data[::-1])
        self.assertEqual(self.result(), [("hold", self.data[::-1])])
        self.src.write_bytes(self.data)
        self.assertEqual(self.result(), [("hold", self.data[::-1])])
        self.assertFalse(self.out.exists())

    def test_interrupted(self):
        with patch.object(a, "emit", side_effect=OSError), self.assertRaises(OSError):
            self.result()
        with self.assertRaises(ValueError):
            self.result()
        self.assertEqual(self.db.execute("SELECT outcome FROM decisions").fetchone(), ("reserved",))
        self.assertFalse(self.out.exists())

    def test_manual_retirement_never_reissues(self):
        with patch.object(a, "emit", side_effect=OSError), self.assertRaises(OSError):
            self.result()
        expected = self.db.execute("SELECT attempt,job,digest,proof FROM decisions").fetchone()
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            updated = self.db.execute("UPDATE decisions SET outcome='retired' WHERE attempt=? "
                                      "AND job=? AND digest=? AND proof=? AND outcome='reserved'", expected)
            self.assertEqual(updated.rowcount, 1)
        self.assertEqual(self.result(), [("retired", None)])
        self.assertFalse(self.out.exists())
        other = "b" * 32 + self.job[32:]
        (self.src.parent / other).write_bytes(self.data)
        (self.src.parent / other).chmod(0o644)
        for v in ("requests", "reports", "av"):
            record = json.loads((a.ROOT / v / self.job).read_bytes())
            record["job"] = other
            (a.ROOT / v / other).write_text(json.dumps(record))
            (a.ROOT / v / other).chmod(0o644)
        self.assertCountEqual(self.result(), [("retired", None), ("issued", None)])
        self.assertFalse(self.out.exists())
        self.assertTrue((self.out.parent / other).is_file())

    def test_collision(self):
        self.out.write_bytes(b"existing")
        with self.assertRaises(FileExistsError):
            self.result()
        self.assertEqual(self.out.read_bytes(), b"existing")

    def test_hardlink(self):
        (self.src.parent / "other").hardlink_to(self.src)
        self.assertEqual(self.result(), [("missing", None)])
        self.assertFalse(self.out.exists())

    def test_missing(self):
        (a.ROOT / "av" / self.job).unlink()
        self.assertEqual(self.result(), [("hold", self.data)])

    def test_duplicate_generation(self):
        (a.ROOT / "requests" / self.job.replace(".mp4", ".bin")).write_bytes(b"{}")
        with self.assertRaises(ValueError):
            self.result()
        self.assertFalse(self.out.exists())

    def test_denials(self):
        for folder, fields in [
            ("requests", dict(action="deny")), ("requests", dict(policy="old")),
            ("requests", dict(until=a.clock()-1)), ("requests", dict(route="other")),
            ("requests", dict(job="other")), ("reports", dict(yara="review")),
            ("reports", dict(media="invalid")), ("reports", dict(result="hold")),
            ("reports", dict(pack="other")), ("reports", dict(job="other")),
            ("reports", dict(bytes=2)), ("reports", dict(expires=a.clock()+5000)),
            ("av", dict(freshness="incomplete")), ("av", dict(av="incomplete")),
            ("av", dict(at=a.clock()+60)), ("av", dict(database="invalid")),
        ]:
            with self.subTest(folder=folder, fields=fields):
                path = a.ROOT / folder / self.job
                old = path.read_bytes()
                self.change(folder, **fields)
                self.assertEqual(self.result(), [("hold", self.data)])
                self.assertFalse(self.out.exists())
                path.write_bytes(old)
                with self.db:
                    self.db.execute("DELETE FROM decisions")


if __name__ == "__main__":
    unittest.main()
