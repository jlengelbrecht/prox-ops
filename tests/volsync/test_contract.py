"""Check the GitOps backup inventory and Alertmanager escalation contract."""
from pathlib import Path
import unittest

import yaml

APPS = Path(__file__).resolve().parents[2] / "kubernetes/apps"
STACK = APPS / "observability/kube-prometheus-stack/app"


class VolSyncTests(unittest.TestCase):
    def test_expected_sources_match_flux(self):
        config = yaml.safe_load((STACK / "alerts/volsync-alerts.yaml").read_text())
        rules = config["spec"]["groups"][0]["rules"]
        inventory = [rule["labels"] for rule in rules
                     if rule.get("record") == "volsync:backup_expected_seconds"]
        expected = []
        source_dirs = {
            str(path.parent.relative_to(APPS.parents[1]))
            for path in APPS.rglob("kustomization.yaml")
            if "components/volsync" in path.read_text()
        }
        for path in APPS.rglob("ks.yaml"):
            content = path.read_text()
            if not any(folder in content for folder in source_dirs):
                continue
            for ks in yaml.safe_load_all(content):
                spec = (ks or {}).get("spec", {})
                if spec.get("path", "").removeprefix("./") in source_dirs:
                    values = spec["postBuild"]["substitute"]
                    expected.append(dict(backup=values["APP"], backup_namespace=values["APP_NS"],
                                         schedule=values.get("VOLSYNC_SCHEDULE", "0 3 * * *")))
        self.assertCountEqual(expected, inventory)

    def test_page_suppresses_only_matching_backup_warning(self):
        secret = yaml.safe_load((STACK / "alertmanager-externalsecret.yaml").read_text())
        template = secret["spec"]["target"]["template"]["data"]["alertmanager.yaml"]
        config = yaml.safe_load(template.split("receivers:", 1)[0])
        self.assertIn({
            "source_matchers": ['alertname = "VolSyncBackupStale"'],
            "target_matchers": ['alertname = "VolSyncBackupOverdue"'],
            "equal": ["namespace", "backup"],
        }, config["inhibit_rules"])
