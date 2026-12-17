"""Only synthetic policy data. Never contact Open Connector."""
import importlib.util
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

FILE = Path(__file__).resolve().parents[2] / "kubernetes/apps/mcp/open-connector/unifi-sync/sync.py"
spec = importlib.util.spec_from_file_location("catalog", FILE)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

TARGET = dict(name=mod.RUNTIME, allowedActions=["*"], blockedActions=[], allowedConnections=["cid"])
OTHER = dict(TARGET, name="MCP OAuth fixture", allowedConnections=["other"])


class Refresh(TestCase):
    def test_exclusivity(self):
        for other in [dict(OTHER, allowedConnections=[]), dict(OTHER, allowConnect=True),
                      dict(OTHER, allowedConnections=["cid"], allowedActions=[]),
                      dict(OTHER, allowedConnections=["cid"], allowedActions=["unifi_network.*"]),
                      dict(OTHER, allowedConnections=["cid"], allowedActions=["unifi_network.unifi_list_events"])]:
            with self.assertRaises(mod.Stop):
                mod.validate_grants([TARGET, other], "cid")
        mod.validate_grants([TARGET, OTHER, dict(OTHER, allowedConnections=[], blockedActions=["unifi_network.*"])], "cid")

    def test_target(self):
        for tokens in [[], [TARGET, TARGET], [dict(TARGET, allowedConnections=[])],
                       [dict(TARGET, blockedActions=["unifi_network.unifi_list_events"])],
                       [dict(TARGET, scope="other")], [dict(TARGET, allowedActions=["other.*"])]]:
            with self.assertRaises(mod.Stop):
                mod.validate_grants(tokens, "cid")

    def test_refresh(self):
        for mode in ("refresh", "current", "inherited", "bad connection", "bad endpoint", "extra", "drift",
                     "runtime block", "deployment miss", "runtime drift", "write", "ungated", "post write"):
            writes = []

            def api(path, method="GET", body=None):
                if method != "GET":
                    writes.append((method, path, body))
                elif path == "/connections":
                    return [dict(id="cid", service=mod.SERVICE, configured=mode != "bad connection",
                                 connectionName=mod.RUNTIME)]
                elif path == "/runtime-policy":
                    policy = dict(deployment=dict(allowedActions=["*"], blockedActions=[]),
                                  runtime=dict(allowedActions=[], blockedActions=[]))
                    if mode == "runtime block" or (mode == "runtime drift" and writes):
                        policy["runtime"]["blockedActions"] = ["unifi_network.unifi_list_events"]
                    if mode == "deployment miss":
                        policy["deployment"]["allowedActions"] = ["other.*"]
                    return policy
                elif path == "/runtime-tokens":
                    return [TARGET, dict(OTHER, allowConnect=mode == "inherited" or (mode == "drift" and bool(writes)))]
                elif path == mod.PROVIDER:
                    tools = set(mod.CURRENT)
                    if writes or mode == "current":
                        tools.update(mod.EXTRA)
                    if mode == "extra":
                        tools.add("unexpected")
                    props = {} if mode == "ungated" else {"approval_receipt_token": {"type": "string"}}
                    write = mode == "write" or (mode == "post write" and bool(writes))
                    action = dict(operationType="write" if write else "read", inputSchema={"properties": props})
                    return dict(service=mod.SERVICE, endpoint="other" if mode == "bad endpoint" else mod.ENDPOINT,
                                enabled=True, syncConnectionId="cid",
                                actions=[dict(action, id=mod.SERVICE + "." + name) for name in tools])
                else:
                    self.fail("unexpected path")

            with self.subTest(mode=mode), patch.object(mod, "request", side_effect=api):
                if mode in ("refresh", "current"):
                    mod.sync()
                else:
                    with self.assertRaises(mod.Stop):
                        mod.sync()
                expected = [("POST", mod.PROVIDER + "/sync", {"connectionId": "cid"})]
                self.assertEqual(writes, expected if mode in ("refresh", "drift", "runtime drift", "post write") else [])
