"""Exercise credential activation and the probe/rollout wiring offline."""

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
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


FAKE_AUTHENTICATOR = """
import json, os, time

class Authenticator:
    def __init__(self, auth_file):
        self.auth_file = auth_file

    def get_access_token(self):
        print('Enter code: SAMPLE-CODE', flush=True)
        if os.environ['FAKE_LOGIN'] == 'error':
            raise RuntimeError('sample-access')
        record = {'access_token': 'sample-access', 'refresh_token': 'sample-refresh',
                  'id_token': 'sample-id', 'account_id': 'sample-account',
                  'expires_at': time.time() + 7200, 'device_code_requested_at': 1}
        if os.environ['FAKE_LOGIN'] == 'incomplete':
            del record['refresh_token']
        with open(self.auth_file, 'w') as stream:
            json.dump(record, stream)

    def get_account_id(self):
        return 'sample-account'
"""


class CodexReconnectTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        package = root / "lib/litellm/llms/chatgpt"
        package.mkdir(parents=True)
        # Regular packages, so an installed LiteLLM can't take precedence.
        for folder in (package, *package.parents[:2]):
            (folder / "__init__.py").touch()
        (root / "lib/litellm/_logging.py").write_text("import logging\nverbose_logger = logging.getLogger()\n")
        (package / "authenticator.py").write_text(FAKE_AUTHENTICATOR)
        self.library = root / "lib"
        self.target = root / "codex"
        self.target.mkdir()
        self.active = self.target / "auth.json"
        self.active.write_text('{"access_token":"previous"}')

    def login(self, mode, settle=0):
        return subprocess.run(
            [sys.executable, "-B", "-c", cli.CODEX_LOGIN, str(self.target), "operation", str(settle)],
            env={"PYTHONPATH": str(self.library), "FAKE_LOGIN": mode},
            capture_output=True, text=True, timeout=30,
        )

    def test_login_replaces_the_active_file(self):
        result = self.login("ok")
        self.assertEqual(result.returncode, 0)
        lines = result.stdout.splitlines()
        self.assertEqual((lines[0], lines[-1]), ("Enter code: SAMPLE-CODE", "codex activated operation"))
        record = json.loads(self.active.read_text())
        self.assertEqual(set(record), {"access_token", "refresh_token", "id_token", "account_id", "expires_at"})
        self.assertEqual(worker.fresh_record("codex", record)["access_token"], "sample-access")
        self.assertEqual(self.active.stat().st_mode & 0o777, 0o600)
        self.assertEqual([path.name for path in self.target.iterdir()], ["auth.json"])

    def test_login_survives_a_refresh_of_the_old_login(self):
        overwritten = threading.Event()

        def late_refresh():
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                if "sample-access" in self.active.read_text():
                    self.active.write_text('{"access_token":"refreshed-old"}')
                    overwritten.set()
                    return
                time.sleep(0.01)

        refresh = threading.Thread(target=late_refresh)
        refresh.start()
        result = self.login("ok", settle=2)
        refresh.join()
        self.assertTrue(overwritten.is_set())
        self.assertEqual(result.returncode, 0)
        self.assertEqual(json.loads(self.active.read_text())["access_token"], "sample-access")

    def test_failed_login_keeps_the_active_file_and_prints_no_token(self):
        for mode, step in (("error", "sign-in"), ("incomplete", "validation")):
            with self.subTest(mode):
                result = self.login(mode)
                self.assertEqual(result.returncode, 1)
                self.assertIn(f"failed during {step}.", result.stdout)
                self.assertNotIn("sample-", result.stdout + result.stderr)
                self.assertEqual(self.active.read_text(), '{"access_token":"previous"}')
                self.assertEqual([path.name for path in self.target.iterdir()], ["auth.json"])

    def test_reconnect_needs_this_login_confirmed(self):
        kube = cli.Kubectl(cli.argparse.Namespace(kubeconfig=None, context="sample"))
        with patch.object(cli, "status", return_value=True) as status:
            with patch.object(kube, "stream", side_effect=lambda *args, timeout: [f"codex activated {args[-2]}"]) as stream:
                self.assertTrue(cli.reconnect_codex(kube, "image"))
            self.assertEqual(stream.call_args.args[:2], ("exec", "deployment/litellm"))
            status.reset_mock()
            with patch.object(kube, "stream", return_value=["codex activated other"]):
                with self.assertRaises(cli.WorkflowError):
                    cli.reconnect_codex(kube, "image")
            status.assert_not_called()

    def test_stream_relays_lines_and_stops_at_the_timeout(self):
        kube = cli.Kubectl(cli.argparse.Namespace(kubeconfig=None, context=None))
        kube.base = [sys.executable, "-u", "-c"]
        with patch("builtins.print") as output:
            self.assertEqual(kube.stream("print('one'); print('two')", timeout=20), ["one", "two"])
            self.assertEqual(output.call_count, 2)
            started = time.monotonic()
            self.assertEqual(kube.stream("import time; print('one'); time.sleep(60)", timeout=2), ["one"])
        self.assertLess(time.monotonic() - started, 20)


if __name__ == "__main__":
    unittest.main()
