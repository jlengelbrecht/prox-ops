"""Temporary files, loopback S3 and an independent Restic repository for the state drill."""

import hashlib
import json
import re
import secrets
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from uuid import uuid4

import yaml
from rehearse import IMAGES, KUBE, container, docker, images, require

POD = yaml.safe_load((KUBE / "apps/siem/copilot/app/statefulset.yaml").read_text())["spec"]
MINIO = next(c["image"] for c in POD["template"]["spec"]["containers"] if c["name"] == "store")
RCLONE = images(KUBE / "apps/object-store/unas-sync/app/cronjob.yaml")["sync"]

# Fixed allowlist. Neither database values nor archive entries supply filenames.
FILES = ("files/config.ini", "files/empty")
OBJECTS = ("objects/export.bin", "objects/nested/index.txt")
ASSETS = FILES + OBJECTS
MEMBERS = ("database.dump",) + ASSETS


def hashes(parts):
    return {name: hashlib.sha256(data).hexdigest() for name, data in parts.items()}


@contextmanager
def running(*args):
    cid = docker("run", "--rm", "-d", *args).decode().strip()
    try:
        yield cid
    finally:
        docker("rm", "-f", cid)


@contextmanager
def storage():
    # Only rclone and MinIO share loopback. No Docker bridge, published ports or host paths.
    common = (
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--tmpfs=/tmp:size=128m,mode=1777",
        "--user=10001:10001",
        "-e",
        "HOME=/tmp",
    )
    password = secrets.token_hex(24)
    with running(
        *common,
        "--network=none",
        "--tmpfs=/data:size=512m,mode=1777",
        "-e",
        "MINIO_ROOT_USER=fixture",
        "-e",
        f"MINIO_ROOT_PASSWORD={password}",
        "-e",
        "MINIO_UPDATE=off",
        MINIO,
        "server",
        "/data",
        "--address",
        "127.0.0.1:9000",
        "--console-address",
        "127.0.0.1:9001",
    ) as server:
        for _ in range(60):
            try:
                docker("exec", server, "curl", "-fsS", "http://127.0.0.1:9000/minio/health/ready")
                break
            except RuntimeError:
                time.sleep(0.25)
        else:
            raise RuntimeError("test object store did not start")
        with running(
            *common,
            f"--network=container:{server}",
            "-e",
            "RCLONE_CONFIG=/dev/null",
            "-e",
            "RCLONE_CONFIG_LAB_TYPE=s3",
            "-e",
            "RCLONE_CONFIG_LAB_PROVIDER=Minio",
            "-e",
            "RCLONE_CONFIG_LAB_ENDPOINT=http://127.0.0.1:9000",
            "-e",
            "RCLONE_CONFIG_LAB_ACCESS_KEY_ID=fixture",
            "-e",
            f"RCLONE_CONFIG_LAB_SECRET_ACCESS_KEY={password}",
            "--entrypoint=/bin/sh",
            RCLONE,
            "-c",
            "sleep 600",
        ) as client:
            assets = Assets(client)
            assets.call("mkdir", "lab:fixture")
            yield assets


class Assets:
    def __init__(self, client):
        self.client = client

    def call(self, *args, data=b""):
        return docker(
            "exec",
            "-i",
            self.client,
            "rclone",
            "--retries=1",
            "--low-level-retries=1",
            "--timeout=10s",
            *args,
            data=data,
        )

    def paths(self, generation):
        require(re.fullmatch("[0-9a-f]{32}", generation), "invalid generation")
        return ((f"/tmp/data/{generation}", FILES), (f"lab:fixture/{generation}", OBJECTS))

    def write(self, generation, parts):
        require(set(parts) == set(ASSETS), "incomplete generation")
        for root, names in self.paths(generation):
            for name in names:
                self.call("rcat", f"{root}/{name}", data=parts[name])

    def read(self, generation):
        parts = {}
        for root, names in self.paths(generation):
            rows = json.loads(self.call("lsjson", "-R", "--files-only", root))
            require(sorted(r["Path"] for r in rows) == sorted(names), "unexpected inventory")
            for name in names:
                parts[name] = self.call("cat", f"{root}/{name}")
        return parts


@dataclass(frozen=True)
class Binding:
    database: str
    attempt: str
    previous: str
    target: str


@contextmanager
def repository():
    # Reuse the dump rehearsal's unprivileged, network-disabled Restic container.
    with running(
        *container("backup")[2:],
        "-e",
        "HOME=/work",
        "-e",
        "RESTIC_REPOSITORY=/work/repo",
        "-e",
        f"RESTIC_PASSWORD={secrets.token_hex(32)}",
        IMAGES["backup"],
        "-c",
        "sleep 1200",
    ) as cid:
        repo = Repository(cid)
        repo.run("restic --no-cache init")
        yield repo


class Repository:
    def __init__(self, cid):
        self.cid = cid

    def run(self, command, data=b""):
        return docker("exec", "-i", self.cid, "sh", "-euc", command, data=data)

    @contextmanager
    def scratch(self):
        # Remove loose copies after each operation. Cold recovery must read Restic.
        root = f"/dump/{uuid4().hex}"
        self.run(f"mkdir {root}")
        try:
            yield root
        finally:
            self.run(f"rm -r -- {root}")

    def save(self, binding, parts):
        require(set(parts) == set(MEMBERS), "missing backup member")
        metadata = {"version": 1, "binding": asdict(binding), "hashes": hashes(parts)}
        with self.scratch() as folder:
            self.run(f"mkdir -p {folder}/files {folder}/objects/nested")
            for name in MEMBERS:
                self.run(f"cat > {folder}/{name}", parts[name])
            self.run(f"cat > {folder}/manifest.json", json.dumps(metadata).encode())
            return self.snapshot(folder, binding)

    def snapshot(self, folder, binding):
        require(re.fullmatch("[0-9a-f]{32}", binding.attempt), "invalid tag")
        output = self.run(
            f"cd {folder} && restic --no-cache backup --json --tag {binding.attempt} ."
        )
        (snapshot,) = [
            row["snapshot_id"]
            for row in map(json.loads, output.splitlines())
            if row["message_type"] == "summary"
        ]
        return snapshot

    def load(self, binding, snapshot):
        require(re.fullmatch("[0-9a-f]{64}", snapshot), "expected full snapshot ID")
        with self.scratch() as root:
            self.run(f"restic --no-cache restore {snapshot} --verify --target {root}")
            return self.read(root, binding)

    def read(self, root, binding):
        listing = (
            self.run(f"cd {root} && find . -mindepth 1 ! -type d -print").decode().splitlines()
        )
        expected = [f"./{member}" for member in (*MEMBERS, "manifest.json")]
        require(sorted(listing) == sorted(expected), "unexpected backup inventory")
        self.run(
            f"cd {root} && for f in {' '.join((*MEMBERS, 'manifest.json'))}; do "
            'test -f "$f"; test ! -L "$f"; done'
        )
        manifest = json.loads(self.run(f"cat {root}/manifest.json"))
        parts = {name: self.run(f"cat {root}/{name}") for name in MEMBERS}
        verify_members(binding, manifest, parts)
        return parts


def verify_members(binding, manifest, parts):
    require(set(parts) == set(MEMBERS), "incomplete backup set")
    require(
        manifest == {"version": 1, "binding": asdict(binding), "hashes": hashes(parts)},
        "mismatched recovery point",
    )
