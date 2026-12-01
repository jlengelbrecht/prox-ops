"""Verify the Open Flow Workbench uses the tested, app-specific browser grant."""
from unittest import TestCase

import yaml

from test_agent_browser_sso import AUTHENTIK, BlueprintLoader, entry, reference


def blueprint_entries(app):
    manifest = yaml.safe_load((AUTHENTIK / f"configmap-{app}.yaml").read_text())
    return yaml.load(manifest["data"][f"{app}.yaml"], Loader=BlueprintLoader)["entries"]


class OpenFlowBrowserSSOTests(TestCase):
    def test_workbench_reuses_the_tested_identity_checks(self):
        model = "authentik_policies_expression.expressionpolicy"
        flow_policy = entry(blueprint_entries("open-flow"), model, "policy-open-flow-workbench-access")
        connector_policy = entry(
            blueprint_entries("open-connector"), model, "policy-open-connector-dashboard-access"
        )
        self.assertEqual(flow_policy["attrs"]["expression"], connector_policy["attrs"]["expression"])

    def test_workbench_replaces_the_admin_only_binding(self):
        entries = blueprint_entries("open-flow")
        app = entry(entries, "authentik_core.application", "app-open-flow")
        self.assertEqual(app["attrs"]["policy_engine_mode"], "all")
        target = reference("KeyOf", "app-open-flow")
        administrators = reference("Find", ["authentik_core.group", ["name", "authentik Admins"]])
        bindings = [item for item in entries if item["model"] == "authentik_policies.policybinding"]
        self.assertEqual(bindings, [
            {
                "model": "authentik_policies.policybinding",
                "identifiers": {
                    "target": target,
                    "order": 10,
                    "policy": reference("KeyOf", "policy-open-flow-workbench-access"),
                },
                "attrs": {"enabled": True, "failure_result": False},
            },
            {
                "model": "authentik_policies.policybinding",
                "state": "absent",
                "identifiers": {"target": target, "order": 0, "group": administrators},
                "conditions": [administrators],
            },
        ])
