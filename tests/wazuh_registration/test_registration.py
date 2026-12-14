"""Only synthetic credentials and simulated Open Connector requests."""
import importlib.util
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

DIR = Path(__file__).resolve().parents[2] / "kubernetes/apps/mcp/open-connector/wazuh-registration"
spec = importlib.util.spec_from_file_location("registration", DIR / "register.py")
reg = importlib.util.module_from_spec(spec)
spec.loader.exec_module(reg)

TOKEN = dict(id="target", name=reg.RUNTIME, allowedActions=["flux_read_mcp.*"], blockedActions=["x.*"],
             allowedConnections=["current"], allowedProxies=["other"], allowedTriggers=["a.trigger"])
OTHER = TOKEN | dict(id="other", name="MCP OAuth • other", allowedActions=[], allowedConnections=[])


class Registration(TestCase):
    def test_deny_inherited_access(self):
        for other in [OTHER, OTHER | {"allowedActions": ["*"]}, OTHER | {"allowedActions": [reg.ACTION]},
                      OTHER | {"allowedActions": [reg.SERVICE + ".*"]},
                      OTHER | {"allowedConnections": ["new"]}, OTHER | {"allowConnect": True,
                                                                        "allowedConnections": ["other"]}]:
            with self.assertRaises(reg.Stop):
                reg.preflight([TOKEN, other], "new")
        for restriction in ({"blockedActions": [reg.SERVICE + ".*"]}, {"allowedActions": ["other.*"]},
                            {"allowedConnections": ["old"]}):
            self.assertEqual(reg.preflight([TOKEN, OTHER | restriction], "new")[0], "target")

    def test_no_mutations_on_ambiguous_grant(self):
        for tokens in ([TOKEN, OTHER], [TOKEN, TOKEN], [], [TOKEN | {"allowedActions": []}],
                       [TOKEN | {"allowedConnections": []}], [TOKEN | {"scope": "another"}]):
            with patch.object(reg, "request", return_value=tokens) as call, self.assertRaises(reg.Stop):
                reg.register()
            call.assert_called_once_with("/runtime-tokens")

    def exercise(self, *, drift=False, unexpected=False):
        state = TOKEN.copy()
        provider = {}
        mutations = []

        def api(path, method="GET", body=None):
            if method != "GET":
                mutations.append((method, path))
            if path == "/runtime-tokens":
                return [state.copy()]
            if path == "/custom-mcp" and method == "POST":
                provider.update(body)
                return provider
            if path == "/connections/" + reg.SERVICE:
                return dict(id="new", service=reg.SERVICE, connectionName=reg.CONNECTION)
            if path == reg.PROVIDER and method == "GET":
                if drift:
                    state.update(allowedProxies=["changed"])
                return provider | dict(enabled=True, syncConnectionId="new",
                                       actions=[{"id": "other" if unexpected else reg.ACTION}])
            if path == "/runtime-tokens/target":
                state.update(body)
            return []

        with patch.object(reg, "request", side_effect=api):
            if drift or unexpected:
                with self.assertRaises(reg.Stop):
                    reg.register()
                self.assertEqual(mutations[-1], ("PATCH", reg.PROVIDER))
                self.assertNotIn(("PUT", "/runtime-tokens/target"), mutations)
            else:
                reg.register()
                self.assertEqual(state, TOKEN | {"allowedActions": ["flux_read_mcp.*", reg.ACTION],
                                                "allowedConnections": ["current", "new"]})

    def test_only_exact_grants_added(self):
        self.exercise()

    def test_disable_on_change_or_discovery_failure(self):
        self.exercise(drift=True)
        self.exercise(unexpected=True)
