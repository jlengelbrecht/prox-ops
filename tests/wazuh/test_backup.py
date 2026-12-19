"""Exercise staging on synthetic sources and enforce the two backup boundaries."""
import json
import os
from pathlib import Path
import runpy
import sqlite3
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch

import yaml

BASE = Path(__file__).resolve().parents[2] / "kubernetes/apps/siem"
APP = BASE / "wazuh/app"
STAGE = BASE / "wazuh-backup/stage"
stage = runpy.run_path(str(STAGE / "stage.py"))
native = runpy.run_path(str(APP / "snapshots.py"))


def objects(folder):
    return {(d["kind"], d["metadata"]["name"]): d for d in
            yaml.safe_load_all(subprocess.check_output(["kustomize", "build", folder]))}


class Backup(unittest.TestCase):
    def test_manager_wal_and_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for d in (*stage["DIRECTORIES"], "stage", "api/ssl"):
                (root / d).mkdir()
            (root / "api/ssl/server.key").write_text("ignored")
            (root / "etc/key").write_text("synthetic")
            (root / "etc/key").chmod(0o600)
            (root / "etc/link").symlink_to(root / "etc/key")
            os.mkfifo(root / "queue/fifo")
            db = sqlite3.connect(root / "api/rbac.db")
            try:
                db.execute("pragma journal_mode=wal")
                db.execute("create table x(id)")
                db.execute("insert into x values(9)")
                db.commit()
                db.execute("insert into x values(10)")
                stage["archive"](root, root / "stage")
            finally:
                db.close()
            path = root / "stage/manager.tar"
            with tarfile.open(path) as bundle:
                self.assertEqual(bundle.getmember("etc/key").mode, 0o600)
                self.assertFalse({"api/ssl/server.key", "etc/link", "queue/fifo", "api/rbac.db-wal"}
                                 .intersection(bundle.getnames()))
                (root / "copy.db").write_bytes(bundle.extractfile("api/rbac.db").read())
            copied = sqlite3.connect(root / "copy.db")
            try:
                self.assertEqual(copied.execute("select * from x").fetchall(), [(9,)])
            finally:
                copied.close()
            previous = path.read_bytes()
            with patch.object(os, "fsync", side_effect=OSError), self.assertRaises(OSError):
                stage["archive"](root, root / "stage")
            self.assertEqual(path.read_bytes(), previous)

    def test_native_completeness(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / "index.latest").write_bytes((7).to_bytes(8, "big"))
            snap = {"state": 1, "uuid": "fixture"}
            indices = {"wazuh-alerts-4.x-date": {"snapshots": ["fixture"]},
                       ".kibana_1": {"snapshots": ["fixture"]}}
            (repo / "snap-fixture.dat").touch()
            for state, dashboard, success in [(1, "fixture", True), (1, "other", False), (2, "fixture", False)]:
                snap["state"] = state
                indices[".kibana_1"]["snapshots"] = [dashboard]
                (repo / "index-7").write_text(json.dumps({"snapshots": [snap], "indices": indices}))
                if success:
                    self.assertGreater(native["last_success"](repo), 0)
                else:
                    with self.assertRaises(ValueError):
                        native["last_success"](repo)
        self.assertFalse(native["OPTIONS"]["partial"])
        self.assertFalse(native["OPTIONS"]["include_global_state"])
        self.assertNotIn(".opendistro_security", native["OPTIONS"]["indices"])

    def test_no_repository_on_core_or_archiver(self):
        core = objects(APP)["StatefulSet", "wazuh-core"]["spec"]["template"]["spec"]
        mounts = {c["name"] for c in core["containers"] + core["initContainers"]
                  for m in c["volumeMounts"] if m["name"] == "snapshots"}
        self.assertEqual(mounts, {"security-sync", "indexer"})
        resources = objects(STAGE)
        job = resources["CronJob", "wazuh-stage"]["spec"]["jobTemplate"]["spec"]
        pod = job["template"]["spec"]
        self.assertFalse(pod["automountServiceAccountToken"])
        self.assertNotIn("fsGroup", pod["securityContext"])
        vols = {v["name"]: v for v in pod["volumes"]}
        self.assertEqual(set(vols), {"source", "stage", "code"})
        self.assertEqual(vols["source"]["persistentVolumeClaim"],
                         {"claimName": "state-wazuh-core-0", "readOnly": True})
        self.assertTrue(next(m for m in pod["containers"][0]["volumeMounts"]
                             if m["name"] == "source")["readOnly"])
        self.assertEqual(vols["stage"]["persistentVolumeClaim"]["claimName"], "wazuh-manager-backup")
        for workload in (core, pod):
            self.assertFalse(any("nfs" in v or "hostPath" in v for v in workload["volumes"]))
