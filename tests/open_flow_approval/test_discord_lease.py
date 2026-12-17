import base64
import copy
import json
import os
from pathlib import Path
from io import BytesIO
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch
import uuid

from test_relay import Clock, relay


CHANNEL_ID = "100000000000000001"
BOT_ID = "100000000000000002"
APPROVER_ID = "100000000000000003"
MESSAGE_ID = "100000000000000004"
VAULT_RESULT = {"success": True, "data": {"vaults": [{"name": "AI-Access", "id": "a" * 26, "extra": "private"}]}}
ACTIONS = {"request_timed_access", "timed_access_status", "read_approved_vault_metadata"}


class DiscordLeaseTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.clock = Clock()
        self.store = relay.Store(str(Path(temp.name) / "relay.db"), self.clock,
                                 connection_id="synthetic-homelab-id", receipt_key="synthetic-receipt-key")
        self.poll = relay.DiscordPoll(webhook_token="synthetic-webhook", bot_token="synthetic-discord",
                                      channel_id=CHANNEL_ID, bot_id=BOT_ID, approver_id=APPROVER_ID)
        self.timed = relay.TimedAccess(self.store, self.poll)
        self.service = relay.Relay(self.store, "", "", "http://connector", "synthetic-connector", timed=self.timed)
        self.idem = str(uuid.uuid4())
        self.request = self.timed.submit(relay.TIMED_SCOPE, self.idem)
        self.receipt = self.request["receipt_token"]
        self.id = self.request["request_id"]
        self.message = {
            "id": MESSAGE_ID, "channel_id": CHANNEL_ID, "author": {"id": BOT_ID, "bot": True},
            "poll": {
                "question": {"text": self.poll.question({"id": self.id, "deadline": self.request["deadline"]})},
                "allow_multiselect": False,
                "answers": [
                    {"answer_id": 8, "poll_media": {"text": "Approve"}},
                    {"answer_id": 2, "poll_media": {"text": "Reject"}},
                ],
                "results": {"is_finalized": False},
            },
        }
        self.votes = {2: [], 8: []}
        self.close_count = 0

    def discord(self, method, path):
        if path == f"/messages/{MESSAGE_ID}":
            self.assertEqual(method, "GET")
            return copy.deepcopy(self.message)
        if path == f"/polls/{MESSAGE_ID}/expire":
            self.assertEqual(method, "POST")
            self.message["poll"]["results"]["is_finalized"] = True
            self.close_count += 1
            return copy.deepcopy(self.message)
        self.assertEqual(method, "GET")
        choice = int(path.split("/answers/")[1].split("?")[0])
        self.assertEqual(path, f"/polls/{MESSAGE_ID}/answers/{choice}?limit=100")
        return {"users": self.votes[choice]}

    def announce(self):
        with patch.object(relay, "post_json", return_value={"message_id": MESSAGE_ID}) as post:
            self.timed.reconcile()
        self.assertEqual(post.call_count, 1)
        self.assertEqual(post.call_args.args, (relay.POLL_WEBHOOK, "synthetic-webhook",
                                               {"request_id": self.id, "deadline": self.request["deadline"]}))
        self.advance()

    def advance(self):
        self.clock.now += relay.POLL_CHECK_SECONDS + 1

    def status(self):
        return self.timed.status(self.id, self.receipt)

    def read(self):
        return self.service.read_within_window(self.id, self.receipt)

    def test_approval_opens_one_window_with_two_separately_authorized_reads(self):
        self.announce()
        with patch.object(relay, "post_json", return_value=VAULT_RESULT) as connector:
            with self.assertRaisesRegex(relay.RequestError, "window is not open"):
                self.read()
            self.votes[8] = [{"id": APPROVER_ID}]
            with patch.object(self.poll, "discord", side_effect=self.discord):
                self.timed.reconcile()
            expiry = self.clock.now + 300
            self.assertEqual(self.status()["decision"], "approved")
            self.assertEqual(self.status()["expires_at"], expiry)
            self.assertEqual(self.close_count, 1)
            self.assertEqual(connector.call_count, 0)
            self.assertEqual(self.read(), {"vaults": [{"name": "AI-Access"}]})
            self.advance()
            self.assertEqual(self.read(), {"vaults": [{"name": "AI-Access"}]})
            self.assertEqual(connector.call_count, 2)
            self.assertEqual(self.status()["expires_at"], expiry)
            self.assertEqual(len({call.kwargs["idempotency_key"] for call in connector.call_args_list}), 2)
            for call in connector.call_args_list:
                self.assertEqual(call.args[0], "http://connector/v1/actions/one_password.list_vaults")
                self.assertEqual(call.args[2], {"input": {"filter": 'name eq "AI-Access"'}})
                self.assertEqual(call.kwargs["connection_id"], "synthetic-homelab-id")
            self.clock.now = expiry
            self.assertEqual(self.status()["decision"], "expired")
            with self.assertRaisesRegex(relay.RequestError, "window is not open"):
                self.read()
            self.assertEqual(connector.call_count, 2)

    def test_private_channel_matches_exact_account_without_cursor(self):
        self.announce()
        other = {"id": "100000000000000005"}
        self.votes[8] = [other, {"id": APPROVER_ID}]
        with patch.object(self.poll, "discord", side_effect=self.discord):
            self.timed.reconcile()
        self.assertEqual(self.status()["decision"], "approved")

    def test_incomplete_or_invalid_account_lists_remain_pending(self):
        self.announce()
        self.votes[8] = [{"id": APPROVER_ID}]
        with patch.object(self.poll, "discord", side_effect=self.discord):
            for incomplete in [[{"id": "100000000000000005"}] * 100, [{}], [None]]:
                self.votes[2] = incomplete
                self.timed.reconcile()
                self.assertEqual(self.status()["decision"], "pending")
                self.assertEqual(self.close_count, 0)
                self.advance()

    def test_interrupted_close_recovers_from_the_same_finalized_poll(self):
        self.announce()
        self.votes[8] = [{"id": APPROVER_ID}]

        def interrupt(method, path):
            response = self.discord(method, path)
            if method == "POST":
                raise relay.http.client.IncompleteRead(b"private evidence")
            return response

        with patch.object(self.poll, "discord", side_effect=interrupt), patch("builtins.print") as log:
            self.timed.reconcile()
            self.assertEqual(self.status()["decision"], "pending")
            log.assert_called_once_with(
                "discord_approval scope=homelab_vault_metadata stage=close reason=http_protocol", flush=True)
        self.advance()
        with patch.object(self.poll, "discord", side_effect=self.discord), patch.object(relay, "post_json") as post:
            self.timed.reconcile()
            self.assertEqual(self.status()["decision"], "approved")
            self.assertEqual(self.close_count, 1)
            post.assert_not_called()

    def test_repeated_discord_errors_are_redacted_and_rate_limited(self):
        self.announce()
        failure = relay.urllib.error.HTTPError("private-url", 403, "private reason", {}, None)
        self.addCleanup(failure.close)
        with patch.object(self.poll, "discord", side_effect=failure), patch("builtins.print") as log:
            for _ in range(2):
                self.timed.reconcile()
                self.advance()
            self.assertEqual(self.status()["decision"], "pending")
            log.assert_called_once_with(
                "discord_approval scope=homelab_vault_metadata stage=message reason=http_403", flush=True)

    def test_worker_survives_unexpected_failure_without_granting(self):
        self.announce()
        with patch.object(self.poll, "check", side_effect=[RuntimeError("private"), IndexError("private"), None]) as check:
            def tick(_):
                self.assertEqual(self.status()["decision"], "pending")
                self.advance()
                if check.call_count >= 3:
                    raise StopIteration

            with patch.object(relay.time, "sleep", side_effect=tick), patch("builtins.print") as log:
                with self.assertRaises(StopIteration):
                    self.timed.run()
                self.assertEqual(check.call_count, 3)
                log.assert_any_call(
                    "discord_approval scope=homelab_vault_metadata stage=reconcile reason=internal", flush=True)
                self.assertNotIn("private", str(log.call_args_list))

    def test_legacy_poll_still_requires_exact_request_text(self):
        self.announce()
        question = self.message["poll"]["question"]
        self.assertTrue(question["text"].startswith("Allow reading the AI-Access vault name "))
        legacy = "Omarchy: allow " + question["text"].removeprefix("Allow ")
        self.votes[8] = [{"id": APPROVER_ID}]
        with patch.object(self.poll, "discord", side_effect=self.discord):
            question["text"] = legacy.replace(self.id, str(uuid.uuid4()))
            self.timed.reconcile()
            self.assertEqual(self.status()["decision"], "pending")
            self.assertEqual(self.close_count, 0)
            self.advance()
            question["text"] = legacy
            self.timed.reconcile()
        self.assertEqual(self.status()["decision"], "approved")
        self.assertEqual(self.close_count, 1)

    def test_wrong_voter_untrusted_poll_and_webhook_verdict_do_not_grant(self):
        with patch.object(relay, "post_json", return_value={"decision": "approved"}):
            self.timed.reconcile()
        self.assertEqual(self.status()["decision"], "pending")
        self.advance()
        self.announce()
        with patch.object(self.poll, "discord", side_effect=self.discord):
            self.votes[8] = [{"id": "100000000000000005"}]
            self.timed.reconcile()
            self.assertEqual(self.status()["decision"], "pending")
            self.advance()
            self.votes[8] = [{"id": APPROVER_ID, "bot": True}]
            self.timed.reconcile()
            self.assertEqual(self.status()["decision"], "pending")
            self.advance()
            self.votes[8] = [{"id": APPROVER_ID}]
            self.message["poll"]["question"]["text"] = "Different operation"
            self.timed.reconcile()
            self.assertEqual(self.status()["decision"], "pending")
            self.assertEqual(self.close_count, 0)

    def test_rejection_and_late_vote_never_dispatch(self):
        self.announce()
        with patch.object(relay, "post_json") as connector:
            with patch.object(self.poll, "discord", side_effect=self.discord):
                self.votes[2] = [{"id": APPROVER_ID}]
                self.timed.reconcile()
            self.assertEqual(self.status()["decision"], "rejected")
            with self.assertRaises(relay.RequestError):
                self.read()
            connector.assert_not_called()

    def test_final_evidence_after_deadline_is_discarded(self):
        self.announce()
        self.votes[8] = [{"id": APPROVER_ID}]

        def late_finalization(method, path):
            if method == "POST":
                self.clock.now = self.request["deadline"]
            return self.discord(method, path)

        with patch.object(self.poll, "discord", side_effect=late_finalization):
            self.timed.reconcile()
            self.assertEqual(self.status()["decision"], "timed_out")
            with patch.object(relay, "post_json") as connector:
                with self.assertRaises(relay.RequestError):
                    self.read()
                connector.assert_not_called()

    def test_expiration_closes_poll_even_if_no_decision(self):
        self.announce()
        self.clock.now = self.request["deadline"]
        with patch.object(self.poll, "discord", side_effect=self.discord):
            self.timed.reconcile()
        self.assertEqual(self.status()["decision"], "timed_out")
        self.assertEqual(self.close_count, 1)

    def test_restart_preserves_receipt_and_expiry(self):
        self.assertEqual(self.timed.submit(relay.TIMED_SCOPE, self.idem), {**self.request, "retry": True})
        self.announce()
        self.votes[8] = [{"id": APPROVER_ID}]
        with patch.object(self.poll, "discord", side_effect=self.discord):
            self.timed.reconcile()
        restored = relay.TimedAccess(self.store, self.poll)
        self.assertEqual(restored.status(self.id, self.receipt), self.status())
        with self.assertRaises(relay.RequestError):
            restored.status(self.id, "wrong")
        replacement = relay.DiscordPoll(webhook_token="webhook", bot_token="synthetic-discord",
                                        channel_id=CHANNEL_ID, bot_id=BOT_ID, approver_id=MESSAGE_ID)
        with self.assertRaises(relay.RequestError):
            relay.TimedAccess(self.store, replacement).status(self.id, self.receipt)

    def test_mcp_catalog_is_conditional_and_read_rejects_extra_arguments(self):
        handler = object.__new__(relay.Handler)
        handler.path = "/mcp"
        handler.server = type("Server", (), {"relay": self.service})()

        def call(body):
            data = json.dumps(body).encode()
            handler.headers = {"Authorization": "Bearer fixture", "Content-Length": str(len(data))}
            handler.rfile = BytesIO(data)
            with patch.dict(os.environ, {"MCP_TOKEN": "fixture"}), patch.object(handler, "answer") as answer:
                handler.do_POST()
            return answer.call_args.args[1]["result"]

        base = {"jsonrpc": "2.0", "id": 1}
        tools = {tool["name"] for tool in call({**base, "method": "tools/list"})["tools"]}
        self.assertTrue(ACTIONS <= tools)
        self.assertTrue({"request_approval", "approval_status"}.isdisjoint(tools))
        with patch.object(relay, "post_json") as broker:
            self.service.reconcile()
            result = call({**base, "method": "tools/call", "params": {
                "name": "request_approval", "arguments": {
                    "operation": "homelab_list_ai_access_vault", "idempotency_token": str(uuid.uuid4()),
                },
            }})
            self.assertTrue(result["isError"])
            broker.assert_not_called()
        result = call({**base, "method": "tools/call", "params": {"name": "read_approved_vault_metadata",
                      "arguments": {"request_id": self.id, "receipt_token": self.receipt, "vault": "other"}}})
        self.assertTrue(result["isError"])
        self.assertNotIn(self.receipt, json.dumps(result))
        self.service.timed = None
        tools = {tool["name"] for tool in call({**base, "method": "tools/list"})["tools"]}
        self.assertTrue(ACTIONS.isdisjoint(tools))


class VaultReadTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.clock = Clock()
        self.store = relay.Store(str(Path(temp.name) / "relay.db"), self.clock,
                                 connection_id="fixture", receipt_key="fixture")
        self.poll = relay.DiscordPoll(webhook_token="fixture", bot_token="fixture",
                                     channel_id=CHANNEL_ID, bot_id=BOT_ID, approver_id=APPROVER_ID)
        self.access = relay.VaultAccess(self.store, self.poll, vault_id="a" * 26,
                                            connect_token="fixture", context=object())
        self.certificate = "-----BEGIN CERTIFICATE-----\nZml4dHVyZQ==\n-----END CERTIFICATE-----\n"
        self.idempotency = str(uuid.uuid4())
        request = self.access.call({"phase": "request", "idempotency_token": self.idempotency,
                                    "recipient_certificate": self.certificate})
        self.args = {"request_id": request["request_id"], "receipt_token": request["receipt_token"],
                     "recipient_certificate": self.certificate}
        self.seal_result = relay.seal_vault_result
        encrypt = patch.object(relay, "seal_vault_result",
                               side_effect=lambda data, certificate, timeout: {"vault_read_secret": data})
        encrypt.start()
        self.addCleanup(encrypt.stop)
        self.item_id = "b" * 26
        self.item = {"id": self.item_id, "vault": {"id": "a" * 26}, "title": "example",
                     "fields": [{"label": "credential", "type": "CONCEALED", "value": "synthetic"}]}

    def decide(self, decision, expiry):
        with self.store.connect() as db:
            db.execute("UPDATE discord_access_windows SET decision=?, expires_at=? WHERE id=?",
                       (decision, expiry, self.args["request_id"]))

    def test_denial_pending_rejected_expired_and_wrong_receipt(self):
        with patch.object(relay, "request_json") as get:
            for decision, expiry in (("pending", None), ("rejected", None),
                                     ("approved", self.clock() - 1)):
                self.decide(decision, expiry)
                with self.assertRaises(relay.RequestError):
                    self.access.call({**self.args, "phase": "list_items"})
            self.decide("approved", self.clock() + 60)
            with self.assertRaises(relay.RequestError):
                self.access.call({**self.args, "phase": "list_items", "receipt_token": "other"})
            get.assert_not_called()

    def test_approved_receipt_reads_more_than_one_item(self):
        self.decide("approved", self.clock() + 60)
        other = {**self.item, "id": "c" * 26, "title": "another"}
        with patch.object(relay, "request_json", side_effect=[[self.item, other], self.item, other]) as get:
            self.assertEqual(self.access.call({**self.args, "phase": "list_items"}),
                             {"vault_read_secret": {"items": [self.item, other]}})
            for item in (self.item, other):
                self.assertEqual(self.access.call({**self.args, "phase": "get_item", "item_id": item["id"]}),
                                 {"vault_read_secret": {"item": item}})
                self.assertEqual(get.call_args.args[0].full_url,
                                 f"https://onepassword-connect:8443/v1/vaults/{'a' * 26}/items/{item['id']}")

    def test_cross_vault_overrides_and_path_injection_are_denied(self):
        self.decide("approved", self.clock() + 60)
        with patch.object(relay, "request_json") as get:
            for params in ({"vault_id": "c" * 26}, {"item_id": "../items"},
                           {"item_id": self.item_id, "method": "POST"}):
                with self.assertRaises(relay.RequestError):
                    self.access.call({**self.args, "phase": "get_item", **params})
            get.assert_not_called()
            get.return_value = {**self.item, "vault": {"id": "c" * 26}}
            with self.assertRaisesRegex(relay.RequestError, "identity"):
                self.access.call({**self.args, "phase": "get_item", "item_id": self.item_id})

    def test_attachment_is_protected_and_read_requires_unexpired_receipt(self):
        self.decide("approved", self.clock() + 60)
        args = {**self.args, "phase": "get_file", "item_id": self.item_id, "file_id": "d" * 26}
        with patch.object(relay, "request_body", return_value=b"fixture") as fetch:
            self.assertEqual(self.access.call(args), {"vault_read_secret": {"file_base64": "Zml4dHVyZQ=="}})
            self.assertTrue(fetch.call_args.args[0].full_url.endswith(f"/files/{'d' * 26}/content"))
            self.decide("approved", self.clock() - 1)
            with self.assertRaises(relay.RequestError):
                self.access.call(args)
            fetch.assert_called_once()

    def test_vote_and_receipt_are_vault_scoped(self):
        metadata = relay.TimedAccess(self.store, self.poll)
        grant = metadata.submit(relay.TIMED_SCOPE, str(uuid.uuid4()))
        with self.assertRaises(relay.RequestError):
            self.access.call({"phase": "list_items", "request_id": grant["request_id"],
                              "receipt_token": grant["receipt_token"],
                              "recipient_certificate": self.certificate})
        message = self.poll.question({"id": self.args["request_id"], "deadline": self.clock(),
                                      "scope": relay.VAULT_READ_SCOPE})
        self.assertTrue(message.startswith("Allow read-only access to items in the AI-Access vault for 5 minutes?"))
        self.assertEqual(relay.vault_read_tool()["name"], "ai_access_read")


    def write_access(self):
        access = relay.VaultAccess(self.store, self.poll, vault_id="a" * 26,
                                   connect_token="synthetic-write", context=None, write=True)
        request = access.call({"phase": "request", "idempotency_token": str(uuid.uuid4()),
                               "recipient_certificate": self.certificate})
        args = {key: request[key] for key in ("request_id", "receipt_token")}
        return access, args

    def write_envelope(self, access, receipt, *, phase, item, item_id=None):
        args = {"phase": phase, "request_id": receipt["request_id"], "mutation_id": str(uuid.uuid4())}
        if item_id is not None:
            args["item_id"] = item_id
        with tempfile.TemporaryFile() as cert:
            cert.write(access.write_identity.certificate.encode())
            cert.seek(0)
            result = subprocess.run(
                ["/usr/bin/openssl", "cms", "-encrypt", "-aes-256-gcm", "-binary", "-outform", "DER",
                 "-recip", f"/proc/self/fd/{cert.fileno()}"],
                input=json.dumps({**args, "item": item}).encode(), stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, pass_fds=(cert.fileno(),), check=True,
            )
        return {**receipt, **args, "recipient_certificate": self.certificate,
                "write_secret": base64.b64encode(result.stdout).decode()}

    def test_read_and_read_write_require_separate_votes(self):
        access, receipt = self.write_access()
        self.decide("approved", self.clock() + 60)
        poll = self.poll.question({"id": receipt["request_id"], "deadline": self.clock(),
                                   "scope": relay.VAULT_WRITE_SCOPE})
        self.assertIn("read/write access (including item creation and edits)", poll)
        self.assertNotIn("write_recipient_certificate", access.call({"phase": "status", **receipt}))
        self.assertNotIn("create_item", relay.vault_read_tool()["inputSchema"]["properties"]["phase"]["enum"])
        with patch.object(relay, "request_json") as fetch:
            denied = {"phase": "create_item", "mutation_id": str(uuid.uuid4()), "write_secret": "invalid"}
            for target, args in ((self.access, self.args), (access, self.args),
                                 (access, {**receipt, "recipient_certificate": self.certificate})):
                with self.assertRaises(relay.RequestError):
                    target.call({**args, **denied})
            read = {"phase": "list_items", "recipient_certificate": self.certificate, **receipt}
            with self.assertRaises(relay.RequestError):
                self.access.call(read)
            fetch.assert_not_called()
            with self.store.connect() as db:
                db.execute("UPDATE discord_access_windows SET decision='approved', expires_at=? WHERE id=?",
                           (self.clock() + 60, receipt["request_id"]))
            status = access.call({"phase": "status", **receipt})
            self.assertEqual(status["scope"], relay.VAULT_WRITE_SCOPE)
            self.assertEqual(status["write_recipient_certificate"], access.write_identity.certificate)
            fetch.return_value = [self.item]
            self.assertEqual(access.call(read), {"vault_read_secret": {"items": [self.item]}})

    def test_approved_write_requires_authenticated_envelope_and_pinned_vault(self):
        access, receipt = self.write_access()
        with self.store.connect() as db:
            db.execute("UPDATE discord_access_windows SET decision='approved', expires_at=? WHERE id=?",
                       (self.clock() + 60, receipt["request_id"]))
        valid = self.write_envelope(access, receipt, phase="create_item", item={"title": "synthetic"})
        replace = self.write_envelope(access, receipt, phase="replace_item", item={"title": "edit"},
                                      item_id=self.item_id)
        wrong_vault = self.write_envelope(access, receipt, phase="create_item",
                                          item={"title": "synthetic", "vault": {"id": "e" * 26}})
        with patch.object(relay, "request_json", return_value=self.item) as fetch:
            for args in (wrong_vault, {**valid, "write_secret": "AAAA"},
                         {**replace, "item_id": "c" * 26}, {**valid, "mutation_id": str(uuid.uuid4())}):
                with self.assertRaises(relay.RequestError):
                    access.call(args)
            fetch.assert_not_called()
            for args, method, suffix in ((valid, "POST", ""), (replace, "PUT", "/" + self.item_id)):
                self.assertEqual(access.call(args), {"vault_read_secret": {"item": self.item}})
                request = fetch.call_args.args[0]
                self.assertEqual(request.get_method(), method)
                self.assertEqual(request.full_url, f"https://onepassword-connect:8443/v1/vaults/{'a' * 26}/items{suffix}")
                self.assertEqual(json.loads(request.data)["vault"], {"id": "a" * 26})
                with self.assertRaisesRegex(relay.RequestError, "already attempted"):
                    access.call(args)
            self.assertEqual(fetch.call_count, 2)
            with self.store.connect() as db:
                db.execute("UPDATE discord_access_windows SET expires_at=? WHERE id=?",
                           (self.clock(), receipt["request_id"]))
            with self.assertRaisesRegex(relay.RequestError, "not active"):
                access.call(valid)
            self.assertEqual(fetch.call_count, 2)


    def test_unsupported_recipient_fails_before_claim_or_provider_request(self):
        self.certificate = subprocess.run(
            ["/usr/bin/openssl", "req", "-x509", "-newkey", "ed25519", "-noenc",
             "-subj", "/CN=unsupported-recipient", "-days", "1", "-keyout", "/dev/null"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True,
        ).stdout.decode()
        access, receipt = self.write_access()
        with self.store.connect() as db:
            db.execute("UPDATE discord_access_windows SET decision='approved', expires_at=? WHERE id=?",
                       (self.clock() + 60, receipt["request_id"]))
        args = self.write_envelope(access, receipt, phase="create_item", item={"title": "synthetic"})
        with (patch.object(relay, "seal_vault_result", side_effect=self.seal_result),
              patch.object(relay, "request_json") as fetch):
            with self.assertRaisesRegex(relay.RequestError, "result encryption failed"):
                access.call(args)
            fetch.assert_not_called()
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM ai_access_mutations").fetchone()[0], 0)

    def test_dispatched_write_errors_require_verification_before_retry(self):
        access, receipt = self.write_access()

        def late_result(*args, **kwargs):
            self.clock.now += 60
            return self.item

        for failure in ("network", "identity", "expiry", "encryption"):
            with self.subTest(failure=failure):
                with self.store.connect() as db:
                    db.execute("UPDATE discord_access_windows SET decision='approved', expires_at=? WHERE id=?",
                               (self.clock() + 60, receipt["request_id"]))
                args = self.write_envelope(access, receipt, phase="create_item", item={"title": "synthetic"})
                provider = Mock(return_value=self.item)
                encrypt = Mock(return_value={})
                if failure == "network":
                    provider.side_effect = OSError
                elif failure == "identity":
                    provider.return_value = {**self.item, "vault": {"id": "c" * 26}}
                elif failure == "expiry":
                    provider.side_effect = late_result
                else:
                    encrypt.side_effect = [{}, relay.RequestError("AI-Access result encryption failed")]
                with (patch.object(relay, "request_json", provider),
                      patch.object(relay, "seal_vault_result", encrypt)):
                    with self.assertRaisesRegex(relay.RequestError, "Check the vault before retrying"):
                        access.call(args)
                provider.assert_called_once()
                with self.store.connect() as db:
                    self.assertIsNotNone(db.execute("SELECT 1 FROM ai_access_mutations WHERE mutation_id=?",
                                                    (args["mutation_id"],)).fetchone())

    def test_certificate_line_endings_use_the_same_recipient_binding(self):
        idem = str(uuid.uuid4())
        request = {"phase": "request", "idempotency_token": idem}
        crlf = self.certificate.replace("\n", "\r\n")
        admitted = self.access.call({**request, "recipient_certificate": crlf})
        for formatted in (self.certificate, self.certificate.replace("\n", "\r"),
                          self.certificate.removesuffix("\n")):
            replay = self.access.call({**request, "recipient_certificate": formatted})
            self.assertEqual(replay["request_id"], admitted["request_id"])
            self.assertTrue(replay["retry"])
        with self.store.connect() as db:
            db.execute("UPDATE discord_access_windows SET decision='approved', expires_at=? WHERE id=?",
                       (self.clock() + 60, admitted["request_id"]))
        with patch.object(relay, "request_json", return_value=self.item), patch.object(
                relay, "seal_vault_result", return_value={"vault_read_secret": {"cms_base64": "fixture"}}) as seal:
            self.access.call({"phase": "get_item", "request_id": admitted["request_id"],
                              "receipt_token": admitted["receipt_token"], "item_id": self.item_id,
                              "recipient_certificate": self.certificate.removesuffix("\n")})
        self.assertEqual(seal.call_args.args[1], self.certificate.encode("ascii"))

    def test_recipient_cannot_be_substituted_or_rebound(self):
        self.decide("approved", self.clock() + 60)
        altered = self.certificate.replace("Zml4dHVyZQ==", "ZGlmZmVyZW50")
        with patch.object(relay, "request_json") as fetch:
            with self.assertRaisesRegex(relay.RequestError, "different recipient"):
                self.access.call({**self.args, "phase": "list_items", "recipient_certificate": altered})
            with self.assertRaisesRegex(relay.RequestError, "different recipient"):
                self.access.call({"phase": "request", "idempotency_token": self.idempotency,
                                  "recipient_certificate": altered})
            fetch.assert_not_called()


class VaultEncryptionTest(unittest.TestCase):
    def test_cms_round_trip_and_wrong_key_rejection(self):
        with tempfile.TemporaryDirectory() as directory:
            cert, key, wrong_key = (Path(directory) / name for name in ("cert.pem", "key.pem", "wrong.pem"))
            subprocess.run(["/usr/bin/openssl", "req", "-x509", "-newkey", "ec",
                            "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-days", "1",
                            "-subj", "/CN=test", "-keyout", str(key), "-out", str(cert)],
                           capture_output=True, check=True)
            subprocess.run(["/usr/bin/openssl", "genpkey", "-algorithm", "EC",
                            "-pkeyopt", "ec_paramgen_curve:prime256v1", "-out", str(wrong_key)],
                           capture_output=True, check=True)
            protected = {"field": "synthetic-credential", "file_base64": "Zml4dHVyZQ=="}
            sealed = relay.seal_vault_result(protected, relay.recipient_certificate(cert.read_text()), 3)
            self.assertNotIn("synthetic-credential", json.dumps(sealed))
            ciphertext = base64.b64decode(sealed["vault_read_secret"]["cms_base64"], validate=True)
            command = ["/usr/bin/openssl", "cms", "-decrypt", "-binary", "-inform", "DER",
                       "-recip", str(cert), "-inkey"]
            plain = subprocess.run(command + [str(key)], input=ciphertext, capture_output=True, check=True)
            self.assertEqual(json.loads(plain.stdout), protected)
            other = subprocess.run(command + [str(wrong_key)], input=ciphertext, capture_output=True)
            self.assertNotEqual(other.returncode, 0)
