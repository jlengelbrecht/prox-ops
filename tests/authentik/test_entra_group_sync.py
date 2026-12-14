"""Exercise the deployed Entra group filter against both Graph response formats."""

from pathlib import Path
import textwrap
import unittest

import yaml

from test_agent_browser_sso import BlueprintLoader, entry


BLUEPRINTS = (Path(__file__).resolve().parents[2]
              / "kubernetes/apps/security/authentik/app/configmap-blueprints.yaml")


class EntraGroupSyncTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        source = yaml.safe_load(BLUEPRINTS.read_text())["data"]["source-entra.yaml"]
        entries = yaml.load(source, Loader=BlueprintLoader)["entries"]
        mapping = entry(entries, "authentik_sources_oauth.oauthsourcepropertymapping",
                        "mapping-entra-user-groups")
        namespace = {}
        exec("def evaluate(info, properties):\n" + textwrap.indent(mapping["attrs"]["expression"], "    "),
             namespace)
        cls.evaluate = staticmethod(namespace["evaluate"])

    def filtered(self, raw):
        # Authentik merges returned properties. The original list must be filtered in place.
        groups = list(raw)
        self.assertIsNone(self.evaluate({"raw_groups": raw}, {"groups": groups}))
        return groups

    def test_direct_roles_survive_and_unlisted_groups_are_dropped(self):
        for key in ("display_name", "displayName"):
            with self.subTest(key=key):
                self.assertEqual(self.filtered({
                    "a": {key: "nyctr-admins"},
                    "b": {key: "authentik Admins"},
                    "c": {key: "nyctr-members"},
                    "d": {key: "sso-sync-test"},
                }), ["a", "c", "d"])

    def test_ambiguous_or_malformed_groups_cannot_grant_access(self):
        self.assertEqual(self.filtered({
            "a": {"display_name": "nyctr-admins"},
            "b": {"displayName": "nyctr-admins"},
            "c": {"display_name": "nyctr-members", "displayName": "unlisted"},
            "d": {},
            "e": None,
            "f": {"display_name": ["nyctr-admins"]},
        }), [])
