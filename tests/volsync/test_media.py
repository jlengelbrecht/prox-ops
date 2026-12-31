"""Render the same media backup base with each child Flux substitution set."""

import os
import subprocess
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
APPS = ROOT / "kubernetes/apps"
BASE = "./kubernetes/apps/media/config-backup/app"
# Config only. These names deliberately exclude NFS media, scratch and transcodes.
SOURCES = {
    ("media", "plex-config"): (568, "10 */6 * * *", "10Gi"),
    ("media", "sonarr"): (568, "30 */6 * * *", "5Gi"),
    ("media", "radarr"): (568, "50 */6 * * *", "5Gi"),
    ("media", "cleanuparr"): (1000, "10 4 * * *", "5Gi"),
    ("media", "maintainerr"): (1000, "30 4 * * *", "5Gi"),
    ("media", "fileflows-config"): (1000, "10 3 * * *", "5Gi"),
    ("downloads", "qbittorrent"): (568, "30 3 * * *", "5Gi"),
    ("downloads", "sabnzbd"): (568, "50 3 * * *", "5Gi"),
}


def build(path):
    return subprocess.check_output(["kustomize", "build", str(path)], text=True)


def render():
    base = build(ROOT / BASE)
    for ns in ("media", "downloads"):
        for ks in yaml.safe_load_all(build(APPS / ns)):
            spec = ks.get("spec", {})
            if spec.get("path") != BASE:
                continue
            values = spec["postBuild"]["substitute"]
            result = subprocess.run(
                ["flux", "envsubst", "--strict"],
                input=base,
                env={**os.environ, **values},
                text=True,
                capture_output=True,
                check=True,
            )
            yield ns, ks, list(yaml.safe_load_all(result.stdout))


class MediaBackupTests(unittest.TestCase):
    def test_rendered_backups(self):
        seen = []
        for ns, ks, docs in render():
            spec = ks["spec"]
            pvc = spec["postBuild"]["substitute"]["APP"]
            seen.append((ns, pvc))
            with self.subTest(namespace=ns, source=pvc):
                uid, cron, cache = SOURCES[ns, pvc]
                self.assertEqual(ks["metadata"]["namespace"], ns)
                self.assertEqual(spec["targetNamespace"], ns)
                self.assertIn(
                    {"name": pvc.removesuffix("-config"), "namespace": ns},
                    spec["dependsOn"],
                )
                resources = {d["kind"]: d for d in docs}
                self.assertCountEqual(
                    [d["kind"] for d in docs],
                    [
                        "PersistentVolume",
                        "PersistentVolumeClaim",
                        "ExternalSecret",
                        "CiliumNetworkPolicy",
                        "ReplicationSource",
                    ],
                )
                for obj in docs:
                    if obj["kind"] != "PersistentVolume":
                        self.assertEqual(obj["metadata"]["namespace"], ns)

                source = resources["ReplicationSource"]
                self.assertEqual(source["metadata"]["name"], pvc)
                self.assertEqual(source["spec"]["sourcePVC"], pvc)
                self.assertEqual(source["spec"]["trigger"], {"schedule": cron})
                restic = source["spec"]["restic"]
                self.assertEqual(restic["copyMethod"], "Snapshot")
                self.assertEqual(
                    restic["volumeSnapshotClassName"], "ceph-block-snapshot"
                )
                self.assertEqual(restic["cacheCapacity"], cache)
                self.assertEqual(
                    restic["retain"],
                    {"within": "2d", "daily": 7, "weekly": 4, "monthly": 3},
                )
                security = restic["moverSecurityContext"]
                self.assertIs(security["runAsNonRoot"], True)
                for field in ("runAsUser", "runAsGroup", "fsGroup"):
                    self.assertEqual(security[field], uid)
                policy = resources["CiliumNetworkPolicy"]["spec"]
                self.assertEqual(
                    policy["endpointSelector"]["matchLabels"], restic["moverPodLabels"]
                )
                self.assertEqual(
                    restic["moverPodLabels"], {"volsync.homelab0.org/mover": pvc}
                )
                for direction in ("ingress", "egress"):
                    self.assertIs(policy["enableDefaultDeny"][direction], True)
                    self.assertEqual(policy[direction], [{}])

                pv = resources["PersistentVolume"]
                claim = resources["PersistentVolumeClaim"]
                for obj in (pv, claim):
                    self.assertEqual(
                        obj["metadata"]["annotations"][
                            "kustomize.toolkit.fluxcd.io/prune"
                        ],
                        "disabled",
                    )
                self.assertEqual(pv["spec"]["persistentVolumeReclaimPolicy"], "Retain")
                self.assertEqual(
                    pv["spec"]["nfs"]["path"],
                    f"/var/nfs/shared/proxmox/volsync/{ns}/{pvc}",
                )
                self.assertEqual(pv["metadata"]["name"], f"volsync-repo-{ns}-{pvc}")
                self.assertEqual(claim["spec"]["volumeName"], pv["metadata"]["name"])
                name = claim["metadata"]["name"]
                self.assertEqual(
                    pv["spec"]["claimRef"], {"name": name, "namespace": ns}
                )
                self.assertEqual(
                    restic["moverVolumes"],
                    [
                        {
                            "mountPath": "repo",
                            "volumeSource": {
                                "persistentVolumeClaim": {"claimName": name}
                            },
                        }
                    ],
                )
                secret = resources["ExternalSecret"]["spec"]
                self.assertEqual(restic["repository"], f"{pvc}-volsync")
                self.assertEqual(secret["target"]["name"], restic["repository"])
                self.assertEqual(
                    secret["target"]["template"]["data"],
                    {
                        "RESTIC_REPOSITORY": "/mnt/repo/restic",
                        "RESTIC_PASSWORD": "{{ .RESTIC_PASSWORD }}",
                    },
                )
                self.assertEqual(
                    secret["data"],
                    [
                        {
                            "secretKey": "RESTIC_PASSWORD",
                            "remoteRef": {
                                "key": f"volsync-{ns}-{pvc}",
                                "property": "RESTIC_PASSWORD",
                            },
                        }
                    ],
                )
        self.assertCountEqual(seen, SOURCES.keys())
