import copy
import json
import os
from pathlib import Path
from io import BytesIO
import tempfile
import unittest
from unittest.mock import patch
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
        self.assertEqual(path, f"/polls/{MESSAGE_ID}/answers/{choice}?limit=1&after={int(APPROVER_ID) - 1}")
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
        result = call({**base, "method": "tools/call", "params": {"name": "read_approved_vault_metadata",
                      "arguments": {"request_id": self.id, "receipt_token": self.receipt, "vault": "other"}}})
        self.assertTrue(result["isError"])
        self.assertNotIn(self.receipt, json.dumps(result))
        self.service.timed = None
        tools = {tool["name"] for tool in call({**base, "method": "tools/list"})["tools"]}
        self.assertTrue(ACTIONS.isdisjoint(tools))


class Qwen4HandoffTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.clock = Clock()
        self.store = relay.Store(str(Path(temp.name) / "relay.db"), self.clock,
                                 connection_id="fixture", receipt_key="fixture")
        self.poll = relay.DiscordPoll(webhook_token="fixture", bot_token="fixture",
                                     channel_id=CHANNEL_ID, bot_id=BOT_ID, approver_id=APPROVER_ID)
        self.release = relay.Qwen4KeyHandoff(self.store, self.poll, vault_id="a" * 26,
                                            item_id="b" * 26, connect_token="fixture", context=object())
        request = self.release.call({"phase": "request", "idempotency_token": str(uuid.uuid4())})
        self.args = {"phase": "redeem", "request_id": request["request_id"],
                     "receipt_token": request["receipt_token"]}
        self.item = {"id": "b" * 26, "vault": {"id": "a" * 26}, "title": "litellm-qwen4-test",
                     "fields": [{"label": "api-key", "type": "CONCEALED", "value": "sk-fixture-only-000"}]}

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
                    self.release.call(self.args)
            self.decide("approved", self.clock() + 60)
            with self.assertRaises(relay.RequestError):
                self.release.call({**self.args, "receipt_token": "other"})
            get.assert_not_called()

    def test_one_exact_read_and_no_replay(self):
        self.decide("approved", self.clock() + 60)
        with patch.object(relay, "request_json", return_value=self.item) as get:
            self.assertEqual(self.release.call(self.args), {"litellm_token": "sk-fixture-only-000"})
            self.assertEqual(
                get.call_args.args[0].full_url,
                f"https://onepassword-connect:8443/v1/vaults/{'a' * 26}/items/{'b' * 26}",
            )
            with self.assertRaisesRegex(relay.RequestError, "already redeemed"):
                self.release.call(self.args)
            get.assert_called_once()
        with self.store.connect() as db:
            self.assertEqual(set(db.execute("SELECT * FROM discord_key_redemptions").fetchone().keys()),
                             {"id", "expires_at"})

    def test_provider_mismatch_and_ambiguous_fields_fail_closed(self):
        self.decide("approved", self.clock() + 60)
        self.item["fields"] *= 2
        with patch.object(relay, "request_json", return_value=self.item) as get:
            with self.assertRaisesRegex(relay.RequestError, "concealed"):
                self.release.call(self.args)
            with self.assertRaisesRegex(relay.RequestError, "already redeemed"):
                self.release.call(self.args)
            get.assert_called_once()

    def test_vote_names_exact_item_and_scope(self):
        message = self.poll.question({"id": self.args["request_id"], "deadline": self.clock(),
                                      "scope": relay.QWEN4_SCOPE})
        self.assertTrue(message.startswith("Allow one read of the AI-Access litellm-qwen4-test key for 5 minutes?"))
        self.assertEqual(relay.qwen4_tool()["name"], "qwen4_key_handoff")
