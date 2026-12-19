"""Guard the disposable restore's data, credential and network boundaries."""
import hashlib
import runpy
import unittest
from unittest.mock import patch

from test_backup import APP, BASE, objects

FOLDER = BASE / "wazuh-restore/app/restore"


class Restore(unittest.TestCase):
    def test_isolation(self):
        cfg = objects(FOLDER)
        self.assertEqual({k for k, _ in cfg}, {"Job", "ConfigMap"})
        job = cfg["Job", "wazuh-restore-drill"]["spec"]
        self.assertEqual(job["backoffLimit"], 0)
        pod = job["template"]["spec"]
        self.assertFalse(pod["automountServiceAccountToken"])
        policy = objects(FOLDER.parent)
        deny = policy["CiliumNetworkPolicy", "wazuh-restore-drill"]["spec"]
        self.assertEqual(job["template"]["metadata"]["labels"], deny["endpointSelector"]["matchLabels"])
        probe = policy["Job", "wazuh-restore-preflight"]["spec"]["template"]["spec"]
        self.assertEqual(pod["nodeSelector"], probe["nodeSelector"])
        volumes = {v["name"]: v for v in pod["volumes"]}
        self.assertEqual({n for n, v in volumes.items() if "persistentVolumeClaim" in v},
                         {"native-repo", "state-repo"})
        self.assertEqual({n for n, v in volumes.items() if "ephemeral" in v}, {"native", "state", "index"})
        self.assertEqual({n for n, v in volumes.items() if "secret" in v}, {"admin"})
        for part in ("native", "state"):
            self.assertTrue(volumes[part + "-repo"]["persistentVolumeClaim"]["readOnly"])
        for c in pod["initContainers"] + pod["containers"]:
            mounts = {m["name"]: m for m in c["volumeMounts"]}
            name = c["name"]
            self.assertEqual("admin" in mounts, name == "verify")
            self.assertFalse(c.get("ports"))
            self.assertFalse(c["securityContext"]["allowPrivilegeEscalation"])
            repos = {n for n in mounts if n.endswith("-repo")}
            if name in ("native", "state"):
                self.assertEqual(repos, {name + "-repo"})
                self.assertTrue(mounts[name + "-repo"]["readOnly"])
                self.assertTrue(mounts[name + "-repo"]["subPath"].startswith("volsync/siem/"))
            else:
                self.assertFalse(repos)
                self.assertFalse(any("valueFrom" in env for env in c.get("env", [])))
            if name == "replay":
                self.assertEqual(set(mounts), {"rules", "code", "tls", "private"})
        self.assertEqual((APP / "opensearch.yml").read_bytes(), (FOLDER / "opensearch.yml").read_bytes())
        digest = hashlib.sha256((APP / "kubernetes_rules.xml").read_bytes()).hexdigest()
        self.assertEqual(runpy.run_path(str(FOLDER / "inspect_state.py"))["RULE_HASH"], digest)

    def test_reject_security_index_or_global_state(self):
        restore = runpy.run_path(str(FOLDER / "verify_index.py"))["restore"]
        import time
        for global_state, name in [(True, "wazuh-alerts-4.x-test"), (False, ".opendistro_security")]:
            snap = {"snapshot": "seed", "indices": [name], "state": "SUCCESS",
                    "start_time_in_millis": int(time.time() * 1000), "include_global_state": global_state,
                    "end_time_in_millis": int(time.time() * 1000)}
            calls = []

            def fake(method, path, *args):
                calls.append(method)
                return {"snapshots": [snap]}

            with patch.dict(restore.__globals__, api=fake), self.assertRaises(SystemExit):
                restore()
            self.assertEqual(calls, ["PUT", "GET"])

    def test_journal_recovery_fields(self):
        import io
        import json
        journal = runpy.run_path(str(FOLDER / "inspect_state.py"))["journal"]
        row = {"auditTimeNs": "1797639480000000000", "code": "403",
               "auditID": "00000000-0000-4000-8000-000000000001"}
        complete = json.dumps(row).encode() + b"\n"
        self.assertEqual(list(journal(io.BytesIO(complete + b'{"audit'))), [1797639480])
        for key in row:
            for bad in ({k: v for k, v in row.items() if k != key}, row | {key: 17}, row | {key: ""}):
                with self.assertRaises(SystemExit):
                    list(journal(io.BytesIO(json.dumps(bad).encode() + b"\n")))

    def test_overview_checks_each_reference(self):
        overview = runpy.run_path(str(FOLDER / "verify_index.py"))["overview"]
        docs = runpy.run_path(str(BASE / "overview/overview.py"))["build"]()
        data = {d["type"] + ":" + d["id"]: {d["type"]: d["attributes"], "references": d["references"]}
                for d in docs}

        def fake(index, body):
            hits = [{"_id": key, "_source": data[key]} for key in body["query"]["ids"]["values"]]
            return {"hits": {"hits": hits}}

        with patch.dict(overview.__globals__, search=fake):
            overview()
            card = next(d for d in data.values() if "visualization" in d and d["references"])
            card["references"] = []
            with self.assertRaises(SystemExit):
                overview()
