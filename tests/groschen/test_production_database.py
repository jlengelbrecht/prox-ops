"""Render the shared cluster and check both Groschen databases."""

from pathlib import Path
import subprocess
import unittest

import yaml


APP = Path(__file__).resolve().parents[2] / "kubernetes/apps/database/cluster/app"


class ProductionDatabaseTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        rendered = subprocess.check_output(["kubectl", "kustomize", str(APP)], text=True)
        cls.docs = {(d["kind"], d["metadata"]["name"]): d
                    for d in yaml.safe_load_all(rendered) if d}
        cls.cluster = cls.docs["HelmRelease", "postgres-cluster"]["spec"]["values"]["cluster"]

    def test_separate_databases_and_restricted_roles(self):
        for name, login in [("groschen", "groschen"), ("groschen-prod", "groschen_prod")]:
            with self.subTest(login=login):
                db = self.docs["Database", name]
                self.assertEqual(db["metadata"]["namespace"], "database")
                self.assertEqual(db["spec"], {
                    "name": login, "owner": login, "cluster": {"name": "postgres"},
                    "ensure": "present",
                })
                roles = [r for r in self.cluster["roles"] if r["name"] == login]
                self.assertEqual(roles, [{
                    "name": login, "ensure": "present", "login": True,
                    "superuser": False, "createdb": False, "createrole": False,
                    "replication": False, "bypassrls": False, "connectionLimit": 24,
                    "passwordSecret": {"name": name + "-db-credentials"},
                }])

    def test_production_password_has_a_separate_source(self):
        name = "groschen-prod-db-credentials"
        secret = self.docs["ExternalSecret", name]
        self.assertEqual(secret["metadata"]["namespace"], "database")
        spec = secret["spec"]
        self.assertEqual(spec["secretStoreRef"], {
            "name": "onepassword-connect", "kind": "ClusterSecretStore"})
        self.assertEqual(spec["target"]["name"], name)
        template = spec["target"]["template"]
        self.assertEqual(template["type"], "kubernetes.io/basic-auth")
        self.assertEqual(template["data"], {
            "username": "groschen_prod", "password": "{{ .dbPassword }}"})
        self.assertEqual(spec["data"], [{
            "secretKey": "dbPassword",
            "remoteRef": {"key": "postgres-cluster", "property": "GROSCHEN_PROD_PASSWORD"},
        }])

    def test_host_rules_restrict_each_login_to_its_database(self):
        rules = self.cluster["postgresql"]["pg_hba"]
        for login, transport in [("groschen", "host"), ("groschen_prod", "hostssl")]:
            with self.subTest(login=login):
                applicable = [rule for rule in rules
                              if rule.split()[2] in (login, "all")]
                self.assertEqual(applicable, [
                    f"{transport} {login} {login} all scram-sha-256",
                    f"host all {login} all reject",
                ])


if __name__ == "__main__":
    unittest.main()
