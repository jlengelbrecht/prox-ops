import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
import uuid
from unittest.mock import patch

from test_relay import Clock, relay

PATH = Path(__file__).resolve().parents[2] / "kubernetes/apps/mcp/open-flow-approval/app/privileged_mcp.py"
SPEC = importlib.util.spec_from_file_location("privileged_mcp", PATH)
gateway = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(gateway)
SCOPE = "proxmox-mcp"
CREDENTIAL = "Bearer synthetic-upstream-credential"
UPSTREAM = relay.PRIVILEGED_MCP[SCOPE][1]


class PrivilegedMcpTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.clock = Clock()
        self.store = relay.Store(str(Path(temp.name) / "relay.db"), self.clock,
                                 connection_id="synthetic-homelab-id", receipt_key="synthetic-receipt-key")
        notifier = relay.DiscordPoll(webhook_token="fixture-webhook", bot_token="fixture-discord",
                                     channel_id="100000000000000001", bot_id="100000000000000002",
                                     approver_id="100000000000000003")
        self.access = relay.TimedAccess(self.store, notifier, scope=SCOPE)
        self.gate = gateway.PrivilegedMcp(SCOPE, UPSTREAM, self.access, relay.RequestError)

    def call(self, name, arguments=None, *, gate=None, auth=CREDENTIAL):
        request = {"jsonrpc": "2.0", "id": 13, "method": "tools/call",
                   "params": {"name": name, "arguments": arguments or {}}}
        status, headers, body = (gate or self.gate).post(request, auth, {"Mcp-Session-Id": "fixture-session"})
        self.assertEqual(status, 200)
        return json.loads(body)["result"]["structuredContent"]

    def seed_decision(self, request_id, verdict):
        expiry = self.clock() + relay.ACCESS_SECONDS if verdict == "approved" else None
        with self.store.connect() as db:
            db.execute("UPDATE discord_access_windows SET decision=?,expires_at=? WHERE id=?",
                       (verdict, expiry, request_id))

    def test_pending_first_call_then_two_distinct_tools_with_one_receipt(self):
        first_result = {"jsonrpc": "2.0", "id": 13, "result": {"structuredContent": {"vm": 1}}}
        with patch.object(gateway, "forward", return_value=(200, {}, json.dumps(first_result).encode())) as access:
            request = self.call("list_vms")
            self.assertTrue(request["approval_required"])
            self.assertEqual(request["scope"], SCOPE)
            self.assertEqual(request["decision"], "pending")
            receipt = {gateway.RECEIPT_FIELD: request[gateway.RECEIPT_FIELD]}
            self.assertEqual(self.call(gateway.STATUS_TOOL, receipt)["decision"], "pending")
            self.assertEqual(self.call("list_vms", receipt)["decision"], "pending")
            access.assert_not_called()
            self.seed_decision(request["request_id"], "approved")
            self.assertEqual(self.call(gateway.STATUS_TOOL, receipt)["decision"], "approved")
            for action in ["list_vms", "list_nodes"]:
                self.assertEqual(self.call(action, {**receipt, "target": "fixture"}), {"vm": 1})
                request_sent = access.call_args.args[-1]
                self.assertEqual(request_sent["params"], {"name": action, "arguments": {"target": "fixture"}})
                self.assertEqual(access.call_args.args[:4],
                                 (UPSTREAM, CREDENTIAL, {"Mcp-Session-Id": "fixture-session"}, "POST"))
            self.assertEqual(access.call_count, 2)
            self.clock.now += relay.ACCESS_SECONDS
            self.assertEqual(self.call("list_vms", receipt)["decision"], "expired")
            self.assertEqual(access.call_count, 2)

    def test_status_boundary_on_rejection_expiry_and_other_connection(self):
        admitted = self.call("list_vms")
        receipt = {gateway.RECEIPT_FIELD: admitted[gateway.RECEIPT_FIELD]}
        self.seed_decision(admitted["request_id"], "rejected")
        with patch.object(gateway, "forward") as access:
            self.assertEqual(self.call("list_vms", receipt)["decision"], "rejected")
            alternative_scope = "unifi-mcp"
            alternative = relay.TimedAccess(self.store, self.access.poll, scope=alternative_scope)
            alternate_gate = gateway.PrivilegedMcp(alternative_scope, relay.PRIVILEGED_MCP[alternative_scope][1],
                                                  alternative, relay.RequestError)
            with self.assertRaises(gateway.GateError):
                self.call("list_clients", receipt, gate=alternate_gate)
            with self.assertRaises(gateway.GateError):
                self.call("list_vms", receipt, auth="Bearer different-fixture-credential")
            new_request = self.call("list_vms")
            new_receipt = {gateway.RECEIPT_FIELD: new_request[gateway.RECEIPT_FIELD]}
            self.clock.now = new_request["deadline"]
            self.assertEqual(self.call("list_vms", new_receipt)["decision"], "timed_out")
            access.assert_not_called()

    def test_schema_extension_keeps_provider_input_validation(self):
        original = {"jsonrpc": "2.0", "id": 1, "result": {"tools": [{
            "name": "list_vms",
            "description": "List test fixtures.",
            "inputSchema": {
                "type": "object", "properties": {"node": {"type": "string"}},
                "required": ["node"], "additionalProperties": False,
            },
            "outputSchema": {"type": "object", "required": ["results"]},
        }]}}
        catalog = json.loads(gateway.tool_list(json.dumps(original).encode()))["result"]["tools"]
        self.assertEqual([tool["name"] for tool in catalog], ["list_vms", gateway.STATUS_TOOL])
        schema = catalog[0]["inputSchema"]
        self.assertEqual(schema["required"], ["node"])
        self.assertFalse(schema["additionalProperties"])
        self.assertIn(gateway.RECEIPT_FIELD, schema["properties"])
        self.assertNotIn("outputSchema", catalog[0])
        self.assertEqual(catalog[1]["inputSchema"]["required"], [gateway.RECEIPT_FIELD])

    def test_redfish_gate_requires_its_connector_credential(self):
        scope = "redfish-mcp"
        access = relay.TimedAccess(self.store, self.access.poll, scope=scope)
        gate = gateway.PrivilegedMcp(scope, relay.PRIVILEGED_MCP[scope][1], access,
                                     relay.RequestError, token="fixture-redfish-bearer")
        for header in ("", CREDENTIAL):
            with self.subTest(header=header), self.assertRaises(gateway.GateError):
                gate.authorize(header)
        gate.authorize("Bearer fixture-redfish-bearer")
        request = self.call("list_endpoints", gate=gate, auth="Bearer fixture-redfish-bearer")
        self.assertEqual(request["scope"], scope)
        self.assertEqual(request["decision"], "pending")

    def test_legacy_vault_request_receipt_remains_usable(self):
        vault = relay.TimedAccess(self.store, self.access.poll)
        data = vault.submit(relay.TIMED_SCOPE, str(uuid.uuid4()))
        self.assertEqual(vault.status(data["request_id"], data["receipt_token"])["scope"], relay.TIMED_SCOPE)
        with self.assertRaises(relay.RequestError):
            self.access.status(data["request_id"], data["receipt_token"])
