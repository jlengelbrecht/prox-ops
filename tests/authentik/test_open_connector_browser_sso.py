"""Exercise the dedicated browser identity's Open Connector grant."""
from types import SimpleNamespace
from unittest import TestCase
import textwrap

import yaml

from test_agent_browser_sso import AUTHENTIK, BlueprintLoader, candidate, entry, reference


class OpenConnectorBrowserSSOTests(TestCase):
    @classmethod
    def setUpClass(cls):
        manifest = yaml.safe_load((AUTHENTIK / "configmap-open-connector.yaml").read_text())
        cls.entries = yaml.load(manifest["data"]["open-connector.yaml"], Loader=BlueprintLoader)["entries"]

    def test_existing_admin_binding_is_replaced_and_old_deny_is_removed(self):
        self.assertEqual(self.entries[0], {
            "model": "authentik_blueprints.metaapplyblueprint",
            "attrs": {"identifiers": {"name": "Applications"}, "required": True},
        })
        app = entry(self.entries, "authentik_core.application", "app-open-connector")
        self.assertEqual(app["attrs"]["policy_engine_mode"], "all")
        target = reference("KeyOf", "app-open-connector")
        bindings = [item for item in self.entries if item["model"] == "authentik_policies.policybinding"]
        self.assertEqual(bindings, [
            {
                "model": "authentik_policies.policybinding",
                "identifiers": {
                    "target": target,
                    "order": 10,
                    "policy": reference("KeyOf", "policy-open-connector-dashboard-access"),
                },
                "attrs": {
                    "enabled": True,
                    "failure_result": False,
                },
            },
            *[
                {
                    "model": "authentik_policies.policybinding",
                    "state": "absent",
                    "identifiers": {"target": target, "order": old_order, field: old_value},
                    "conditions": [old_value],
                }
                for old_order, field, old_value in (
                    (0, "group", reference("Find", ["authentik_core.group", ["name", "authentik Admins"]])),
                    (90, "policy", reference("Find", [
                        "authentik_policies_expression.expressionpolicy", ["name", "deny-ungranted-ai-browser-test"]
                    ])),
                )
            ],
        ])

    def test_only_existing_admins_and_exact_browser_identity_can_enter(self):
        policy = entry(
            self.entries, "authentik_policies_expression.expressionpolicy", "policy-open-connector-dashboard-access"
        )
        expression = policy["attrs"]["expression"]
        body, *references = expression["value"]
        self.assertEqual(expression["tag"], "Format")
        self.assertEqual(references, [
            reference("Find", ["authentik_core.user", ["path", "agents/browser-test/ai-browser-test"]])
        ] * 2)
        with self.assertRaises(TypeError):
            body % (None, None)
        namespace = {"ak_is_group_member": lambda user, name: user.dashboard_admin and name == "authentik Admins"}
        exec("def evaluate(request):\n" + textwrap.indent(body % (1, 1), "    "), namespace)
        ordinary = {"username": "someone", "pk": 2, "path": "users", "marker": False, "identity": False}
        cases = [
            ("dedicated browser identity", {}, False, True, True),
            ("disabled browser identity", {"active": False}, False, True, False),
            ("wrong account", {"pk": 2}, False, True, False),
            ("replaced marker", {"marker": False}, True, True, False),
            ("missing classification group", {"identity": False}, True, True, False),
            ("renamed identity", {"username": "renamed"}, True, True, False),
            ("invalid elevation", {"admin": True}, True, True, False),
            ("anonymous", {}, False, False, False),
            ("harness identity", {**ordinary, "path": "agents/harnesses"}, True, True, False),
            ("existing administrator", ordinary, True, True, True),
            ("ordinary user", ordinary, False, True, False),
        ]
        for description, overrides, administrator, authenticated, expected in cases:
            with self.subTest(description=description):
                user = candidate(**overrides)
                user.dashboard_admin = administrator
                user.is_authenticated = authenticated
                self.assertIs(namespace["evaluate"](SimpleNamespace(user=user)), expected)
