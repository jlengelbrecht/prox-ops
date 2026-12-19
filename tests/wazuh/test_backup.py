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
            (root / "krt-feed/events.json").write_text("synthetic")
            (root / "etc/key").write_text("synthetic")
            (root / "etc/key").chmod(0o600)
            os.link(root / "etc/key", root / "etc/alias")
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
                self.assertEqual(bundle.extractfile("krt-feed/events.json").read(), b"synthetic")
                self.assertEqual(bundle.getmember("etc/key").mode, 0o600)
                for name in ("etc/alias", "etc/key"):
                    self.assertTrue(bundle.getmember(name).isfile())
                    self.assertEqual(bundle.extractfile(name).read(), b"synthetic")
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
            self.assertFalse(any(item.is_dir() for item in path.parent.iterdir()))
            self.assertTrue((path.parent / ".manager.tar.tmp").stat().st_mode & 0o040)
            stage["archive"](root, root / "stage")
            self.assertFalse((path.parent / ".manager.tar.tmp").exists())

    def test_krt_change_preserves_previous_archive(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for d in (*stage["DIRECTORIES"], "stage"):
                (root / d).mkdir()
            journal = root / "krt-feed/events.json"
            journal.write_bytes(b"first\n")
            stage["archive"](root, root / "stage")
            archive = root / "stage/manager.tar"
            prior = archive.read_bytes()
            original = stage["add"]

            def concurrent(out, path, name, work):
                original(out, path, name, work)
                if name == "krt-feed":
                    with journal.open("ab") as stream:
                        stream.write(b"second\n")

            with patch.dict(stage["archive"].__globals__, add=concurrent), self.assertRaises(ValueError):
                stage["archive"](root, root / "stage")
            self.assertEqual(archive.read_bytes(), prior)
            stage["archive"](root, root / "stage")
            with tarfile.open(archive) as bundle:
                self.assertEqual(bundle.extractfile("krt-feed/events.json").read(), journal.read_bytes())

    def test_native_completeness(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / "index.latest").write_bytes((7).to_bytes(8, "big"))
            snap = {"state": 1, "uuid": "fixture", "name": "seed"}
            indices = {"wazuh-alerts-4.x-date": {"snapshots": ["fixture"]},
                       ".kibana_1": {"snapshots": ["fixture"]}}
            (repo / "snap-fixture.dat").touch()
            for state, dashboard, success in [(1, "fixture", True), (1, "other", False), (2, "fixture", False)]:
                snap["state"] = state
                indices[".kibana_1"]["snapshots"] = [dashboard]
                (repo / "index-7").write_text(json.dumps({"snapshots": [snap], "indices": indices}))
                if success:
                    latest, seed = native["evidence"](repo)
                    self.assertGreater(latest, 0)
                    self.assertEqual(seed, latest)
                    snap["name"] = "ops08-scheduled"
                    (repo / "index-7").write_text(json.dumps({"snapshots": [snap], "indices": indices}))
                    self.assertEqual(native["evidence"](repo), (latest, 0))
                else:
                    with self.assertRaises(ValueError):
                        native["evidence"](repo)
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
        self.assertEqual(set(vols), {"source", "stage", "code", "scratch"})
        state = next(v for v in objects(APP)["StatefulSet", "wazuh-core"]["spec"]["volumeClaimTemplates"]
                     if v["metadata"]["name"] == "state")
        bound = int(state["spec"]["resources"]["requests"]["storage"].removesuffix("Gi"))
        self.assertGreaterEqual(int(vols["scratch"]["emptyDir"]["sizeLimit"].removesuffix("Gi")), 2 * bound)
        self.assertEqual(vols["source"]["persistentVolumeClaim"],
                         {"claimName": "state-wazuh-core-0", "readOnly": True})
        self.assertTrue(next(m for m in pod["containers"][0]["volumeMounts"]
                             if m["name"] == "source")["readOnly"])
        self.assertEqual(vols["stage"]["persistentVolumeClaim"]["claimName"], "wazuh-manager-backup")
        for workload in (core, pod):
            self.assertFalse(any("nfs" in v or "hostPath" in v for v in workload["volumes"]))

    def test_closed_wal_with_readonly_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for d in (*stage["DIRECTORIES"], "stage"):
                (root / d).mkdir()
            (root / "krt-feed/events.json").touch()
            path = root / "api/closed.db"
            db = sqlite3.connect(path)
            db.execute("pragma journal_mode=wal")
            db.execute("create table sample(val)")
            db.execute("insert into sample values(23)")
            db.commit()
            db.close()
            self.assertFalse(Path(str(path) + "-wal").exists())
            path.chmod(0o400)
            path.parent.chmod(0o500)
            try:
                stage["archive"](root, root / "stage")
                self.assertEqual(list(path.parent.iterdir()), [path])
                with tarfile.open(root / "stage/manager.tar") as bundle:
                    (root / "result").write_bytes(bundle.extractfile("api/closed.db").read())
                copied = sqlite3.connect(root / "result")
                try:
                    self.assertEqual(copied.execute("select * from sample").fetchall(), [(23,)])
                finally:
                    copied.close()
            finally:
                path.parent.chmod(0o700)

    def test_preflight_denial_is_distinguishable(self):
        resources = objects(BASE / "wazuh-restore/app")
        match = resources["NetworkPolicy", "wazuh-restore-control"]["spec"]["podSelector"]["matchLabels"]
        deny = resources["CiliumNetworkPolicy", "wazuh-restore-drill"]["spec"]
        selector = deny["endpointSelector"]["matchLabels"]
        for name in ("preflight", "control"):
            pod = resources["Job", "wazuh-restore-" + name]["spec"]["template"]
            labels = pod["metadata"]["labels"].items()
            self.assertTrue(match.items() <= labels)
            self.assertEqual(selector.items() <= labels, name == "preflight")
            self.assertFalse(pod["spec"]["automountServiceAccountToken"])
            self.assertNotIn("volumes", pod["spec"])
        self.assertEqual(deny["egressDeny"], [{"toEntities": ["all"]}])

    def test_snapshot_commission_and_conflict(self):
        configure = native["configure"]
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            state = {}
            seed = []

            def fake(method, path, body=None):
                if method == "GET":
                    return state[path]
                if path.endswith("wait_for_completion=true"):
                    seed.append(body)
                    (repo / "index.latest").touch()
                    return {"snapshot": {"state": "SUCCESS"}}
                if method == "PUT":
                    state[path] = {"ops08": body}
                else:
                    state[path] = {"sm_policy": {"enabled": True, **body}}

            with patch.dict(configure.__globals__, REPO=repo, request=fake, existing=state.get):
                configure()
                configure()
                self.assertEqual(seed, [native["OPTIONS"]])
                state["_plugins/_sm/policies/ops08"]["sm_policy"]["enabled"] = False
                with self.assertRaises(ValueError):
                    configure()
                state["_snapshot/ops08"]["ops08"]["settings"]["location"] = "/other"
                with self.assertRaises(ValueError):
                    configure()
                self.assertEqual(len(seed), 1)
