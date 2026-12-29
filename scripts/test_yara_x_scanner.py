"""Offline failure tests. Real positive and negative controls run in worker readiness."""
import hashlib
import importlib.util
import io
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

APP = Path(__file__).resolve().parents[1] / "kubernetes/apps/siem/yara-x/app"
SPEC = importlib.util.spec_from_file_location("yara_worker", APP / "scan.py")
worker = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(worker)
DATA = b"synthetic stream"
DIGEST = hashlib.sha256(DATA).hexdigest()


class InspectTests(unittest.TestCase):
    def test_invalid_receipts_do_not_scan(self):
        with patch.object(worker.subprocess, "run") as run:
            for payload, digest in [(b"", DIGEST), (DATA, "0" * 64)]:
                with self.assertRaises(ValueError):
                    worker.inspect(io.BytesIO(payload), digest)
            with patch.object(worker, "MAX_BYTES", len(DATA) - 1), self.assertRaises(ValueError):
                worker.inspect(io.BytesIO(DATA), DIGEST)
            run.assert_not_called()

    def test_incomplete_output_never_returns_no_hit(self):
        import json

        def scan(command, **kwargs):
            path = Path(command[-1])
            self.assertEqual(path.read_bytes(), DATA)
            self.assertIn(DIGEST, Path(command[-2]).read_text())
            result = {"path": str(path) + suffix, "rules": [{"identifier": n} for n in ids]}
            return SimpleNamespace(stdout=json.dumps(result), stderr=stderr)

        with patch.object(worker.subprocess, "run", side_effect=scan):
            for ids, suffix, stderr in [
                ([], "", b""),
                (["WholeInput", "WholeInput"], "", b""),
                (["WholeInput"], ".other", b""),
                (["WholeInput"], "", b"warning"),
            ]:
                with self.assertRaises(ValueError):
                    worker.inspect(io.BytesIO(DATA), DIGEST)
            ids, suffix, stderr = ["WholeInput"], "", b""
            self.assertEqual(worker.inspect(io.BytesIO(DATA), DIGEST), [])
            ids.append("SyntheticReview")
            self.assertEqual(worker.inspect(io.BytesIO(DATA), DIGEST), ["SyntheticReview"])


if __name__ == "__main__":
    unittest.main()
