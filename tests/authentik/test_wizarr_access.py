"""Wizarr is for admins only, apart from its invite pages; Plex sign-in stays removed."""

import pathlib
import re
import unittest

import yaml

from test_agent_browser_sso import BlueprintLoader, entry, reference


ROOT = pathlib.Path(__file__).resolve().parents[2]
BLUEPRINTS = ROOT / "kubernetes/apps/security/authentik/app/configmap-blueprints.yaml"


class WizarrAccess(unittest.TestCase):
    def setUp(self):
        self.data = yaml.safe_load(BLUEPRINTS.read_text())["data"]

    def entries(self, name):
        return yaml.load(self.data[name], Loader=BlueprintLoader)["entries"]

    def test_only_admins_pass(self):
        apps = self.entries("applications.yaml")
        # Mode "all": the group is needed as well as the test account exclusion.
        app = entry(apps, "authentik_core.application", "app-wizarr")
        self.assertEqual(app["attrs"]["policy_engine_mode"], "all")
        binding = entry(apps, "authentik_policies.policybinding", "binding-wizarr-admins")
        self.assertEqual(binding["identifiers"]["target"], reference("Find", ["authentik_core.application", ["slug", "wizarr"]]))
        self.assertEqual(binding["attrs"], {"group": reference("Find", ["authentik_core.group", ["name", "authentik Admins"]]), "enabled": True})

    def test_open_paths_are_invite_pages(self):
        proxy = entry(self.entries("providers-proxy.yaml"), "authentik_providers_proxy.proxyprovider", "proxy-wizarr")
        patterns = [re.compile(line) for line in proxy["attrs"]["skip_path_regex"].split()]

        def is_open(path):
            return any(p.search(path) for p in patterns)

        for path in ("/j/abc123", "/join", "/wizard/", "/static/js/app.js", "/image-proxy", "/cinema-posters", "/plex/callback"):
            self.assertTrue(is_open(path), path)
        for path in ("/", "/login", "/admin", "/setup", "/setup/", "/setup/invite", "/settings/servers", "/api/users", "/plex", "/plex/scan", "/plex/scan-specific", "/plex/callback/x"):
            self.assertFalse(is_open(path), path)

    def test_plex_source_stays_removed(self):
        source = entry(self.entries("sources.yaml"), "authentik_sources_plex.plexsource", "source-plex")
        self.assertEqual(source, {"model": "authentik_sources_plex.plexsource", "id": "source-plex", "state": "absent", "identifiers": {"slug": "media-server-access"}})


if __name__ == "__main__":
    unittest.main()
