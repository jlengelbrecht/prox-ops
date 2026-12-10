"""Exercise credential activation and the probe/rollout wiring offline."""

import importlib.util
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[2]
APP = REPO / "kubernetes/apps/ai/litellm/app"


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


worker = load("subscription_worker", APP / "subscription_auth.py")
cli = load("subscription_cli", REPO / "scripts/litellm/subscription_auth.py")


class SubscriptionAuthTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.directories = {provider: root / provider for provider in worker.MODELS}
        self.token_directories = worker.TOKEN_DIRECTORIES
        patcher = patch.object(worker, "TOKEN_DIRECTORIES", self.directories)
        patcher.start()
        self.addCleanup(patcher.stop)
        # Simulate the serving identity without requiring local root.
        uid = patch.object(worker, "PROXY_UID", os.geteuid())
        gid = patch.object(worker, "PROXY_GID", os.getegid())
        uid.start()
        gid.start()
        self.addCleanup(uid.stop)
        self.addCleanup(gid.stop)
        self.source = root / "auth.json"
        self.source.write_text(json.dumps({
            "access_token": "sample-access",
            "refresh_token": "sample-refresh",
            "account_id": "sample-account",
            "expires_at": time.time() + 7200,
        }))
        self.operation = "a" * 32

    def test_stage_is_inactive_until_matching_rollout(self):
        target = self.directories["codex"]
        target.mkdir()
        current = target / "auth.json"
        current.write_text('{"access_token":"previous"}')
        worker.stage("codex", self.source, self.operation)
        self.assertEqual(worker.read_record(current)["access_token"], "previous")
        with patch.dict(os.environ, SUBSCRIPTION_ACTIVATION="b" * 32):
            worker.activate()
        self.assertEqual(worker.read_record(current)["access_token"], "previous")

        with patch.dict(os.environ, SUBSCRIPTION_ACTIVATION=self.operation):
            worker.activate()
            worker.activate()
        self.assertEqual(worker.read_record(current)["access_token"], "sample-access")
        self.assertEqual(current.stat().st_mode & 0o777, 0o600)
        self.assertEqual((current.stat().st_uid, current.stat().st_gid), (worker.PROXY_UID, worker.PROXY_GID))
        self.assertEqual(target.stat().st_mode & 0o777, 0o700)

    def test_stale_stage_preserves_active_file(self):
        worker.stage("codex", self.source, self.operation)
        target = self.directories["codex"]
        current = target / "auth.json"
        current.write_text('{"access_token":"previous"}')
        pending = target / ".subscription-pending.json"
        old = time.time() - worker.MAX_PENDING_AGE - 1
        os.utime(pending, (old, old))
        with patch.dict(os.environ, SUBSCRIPTION_ACTIVATION=self.operation):
            worker.activate()
        self.assertFalse(pending.exists())
        self.assertEqual(worker.read_record(current)["access_token"], "previous")

    def test_grok_only_accepts_the_pinned_token_endpoint(self):
        record = json.loads(self.source.read_text())
        record.update(token_type="Bearer", token_endpoint="https://auth.x.ai/oauth2/token")
        self.assertEqual(worker.fresh_record("grok", record)["refresh_token"], "sample-refresh")
        record["token_endpoint"] = "https://example.com/oauth2/token"
        with self.assertRaisesRegex(ValueError, "invalid_token_endpoint"):
            worker.fresh_record("grok", record)

    def test_token_directory_contract(self):
        release = (APP / "helmrelease.yaml").read_text()
        for env_name, directory in cli.TOKEN_DIRS.items():
            self.assertIn(f"{env_name}: {directory}", release)
        worker_paths = {
            "CHATGPT_TOKEN_DIR": str(self.token_directories["codex"]),
            "XAI_OAUTH_TOKEN_DIR": str(self.token_directories["grok"]),
        }
        self.assertEqual(cli.TOKEN_DIRS, worker_paths)

    def test_probe_uses_distinct_cache_keys(self):
        with patch.object(worker, "build_opener") as opener:
            open_request = opener.return_value.open
            open_request.return_value.__enter__.return_value.read.return_value = b'{"choices":[{}]}'
            for _ in range(2):
                self.assertEqual(worker.probe("grok", "https://example.com", "key"), "connected")
        first, second = [call.args[0] for call in open_request.call_args_list]
        self.assertNotEqual(first.data, second.data)
        self.assertIsNone(first.get_header("Authorization"))
        self.assertEqual(first.get_header("X-litellm-api-key"), "key")
