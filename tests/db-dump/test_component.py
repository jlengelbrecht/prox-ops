"""Render an opt-in consumer locally without touching a cluster."""

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

GUARD = Path(__file__).resolve().parents[2] / "kubernetes/components/pg-upgrade-guard"


class Component(unittest.TestCase):
    def test_component_has_no_active_resources(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            shutil.copytree(GUARD, root / "guard")
            (root / "kustomization.yaml").write_text(
                "apiVersion: kustomize.config.k8s.io/v1beta1\n"
                "kind: Kustomization\ncomponents: [guard]\n"
            )
            result = subprocess.run(
                ["kubectl", "kustomize", str(root)], check=True, capture_output=True, timeout=30
            )
            (config,) = yaml.safe_load_all(result.stdout)
            self.assertEqual(config["kind"], "ConfigMap")
            self.assertEqual(
                config["data"],
                {
                    name: (GUARD / name).read_text()
                    for name in ("guard.py", "journal.sql", "traffic.sql", "reconcile.py")
                },
            )


if __name__ == "__main__":
    unittest.main()
