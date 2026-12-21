"""Refuse unrelated or previously accessed accounts during SOC-06 adoption."""
import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock

SCRIPT = Path(__file__).resolve().parents[2] / "kubernetes/apps/siem/copilot/commission/commission.py"
spec = importlib.util.spec_from_file_location("adopt_pilot", SCRIPT)
adopt = importlib.util.module_from_spec(spec)
spec.loader.exec_module(adopt)
HASH = "$2a$10$" + "A" * 53
DEFAULT = (1, "admin", "admin@admin.com", 1, None, None, 0, "old")


class Adoption(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.marker = Path(directory.name) / "done"
        self.db = MagicMock()
        self.cursor = self.db.cursor.return_value.__enter__.return_value
        self.cursor.rowcount = 1

    def test_bad_hash_never_reaches_mysql(self):
        for value in ["", "invalid", HASH[:-1], "error computing bcrypt"]:
            with self.assertRaises(ValueError):
                adopt.commission(self.db, value, self.marker)
        self.db.cursor.assert_not_called()

    def test_unexpected_rows_never_modified(self):
        rows = [[], [DEFAULT, DEFAULT]]
        for i, value in [(1, "not-admin"), (2, "changed"), (3, 2), (4, 1), (5, 1), (6, 1)]:
            rows.append([DEFAULT[:i] + (value,) + DEFAULT[i+1:]])
        for result in rows:
            with self.subTest(result=result):
                self.cursor.reset_mock()
                self.cursor.fetchall.return_value = result
                with self.assertRaises(ValueError):
                    adopt.commission(self.db, HASH, self.marker)
                self.assertEqual(self.cursor.execute.call_count, 1)
                self.db.commit.assert_not_called()
                self.assertFalse(self.marker.exists())

    def test_marker_only_after_commit_and_no_replay(self):
        self.cursor.fetchall.return_value = [DEFAULT]
        self.db.commit.side_effect = RuntimeError()
        with self.assertRaises(RuntimeError):
            adopt.commission(self.db, HASH, self.marker)
        self.assertFalse(self.marker.exists())
        self.db.commit.side_effect = None
        self.cursor.reset_mock()
        self.cursor.fetchall.return_value = [DEFAULT[:-1] + (HASH,)]
        adopt.commission(self.db, HASH, self.marker)
        self.assertEqual(self.cursor.execute.call_count, 1)
        self.assertTrue(self.marker.exists())
        self.db.reset_mock()
        adopt.commission(self.db, HASH, self.marker)
        self.db.cursor.assert_not_called()
