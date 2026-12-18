"""Offline checks on the throwaway restore. Never print data or exceptions."""
from contextlib import closing
from datetime import datetime, timezone
import http.client
import json
from pathlib import Path
import re
import socket
import sqlite3
import ssl
import sys
import time


DATA = Path("/data")
HOST = "127.0.0.1"


def require(ok, category):
    if not ok:
        raise SystemExit(category + " failed")


def inspect():
    snapshots = json.loads(Path("/meta/before").read_text())
    require(len(snapshots) == 1 and snapshots[0]["hostname"] == "volsync", "snapshot selection")
    stamp = datetime.fromisoformat(snapshots[0]["time"])
    age = (datetime.now(timezone.utc) - stamp).total_seconds()
    require(0 <= age <= 7 * 3600, "snapshot age")
    print("snapshot_age_minutes", int(age // 60), flush=True)

    # Include any restored WAL. Never open a missing database in create mode.
    with closing(sqlite3.connect("file:/data/db/db.sqlite3?mode=rw", uri=True)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA query_only=ON")
        require(db.execute("PRAGMA integrity_check").fetchall() == [("ok",)], "SQLite integrity")
        require(db.execute("PRAGMA foreign_key_check").fetchone() is None, "foreign keys")
        for table in ("users", "roles", "admin_roles", "targets", "recordings"):
            count = db.execute("SELECT count(*) FROM " + table).fetchone()[0]
            print(table, count, flush=True)
            require(count > 0, table)
        settings = db.execute("""
            SELECT length(ssh_host_key_ed25519), length(ssh_host_key_rsa),
                   length(encryption_key_fp), recordings_storage FROM parameters
        """).fetchall()
        require(len(settings) == 1, "settings")
        ed, rsa, key, storage = settings[0]
        require(ed and rsa and key, "stored SSH keys and encryption metadata")
        directory = json.loads(storage)
        require(directory["kind"] == "Disk", "recording backend")
        path = (DATA / directory["path"]).resolve(strict=True)
        require(path.is_relative_to(DATA) and path != DATA, "recording location")
        files = sum(p.is_file() and not p.is_symlink() and p.stat().st_size > 0
                    for p in path.rglob("*"))
        require(files > 0, "recording files")
        print("nonempty_recording_files", files, flush=True)

    # Preserve the restored configuration except for listener addresses.
    config = DATA / "warpgate.yaml"
    raw = config.read_text()
    listeners = re.compile(r"""(?m)^([ \t]*listen:[ \t]*["']?)0\.0\.0\.0:(\d+)(["']?[ \t]*)$""")
    ports = {int(match[1]) for match in listeners.findall(raw)}
    require({8888, 2222, 6443} <= ports, "listener configuration")
    config.write_text(listeners.sub(lambda m: m[1] + HOST + ":" + m[2] + m[3], raw))
    print("database and configuration checks passed")


def probe():
    # Trust only the restored TLS certificate inside this offline pod.
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
    context.load_verify_locations(cafile="/cert.pem")
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        try:
            with closing(http.client.HTTPSConnection(HOST, 8888, timeout=3, context=context)) as api:
                api.request("GET", "/@warpgate/api/info")
                if api.getresponse().status != 200:
                    raise OSError
            with socket.create_connection((HOST, 6443), timeout=3) as sock:
                with context.wrap_socket(sock, server_hostname=HOST):
                    pass
            with socket.create_connection((HOST, 2222), timeout=3) as ssh:
                if ssh.recv(8, socket.MSG_WAITALL) != b"SSH-2.0-":
                    raise OSError
            print("HTTPS health, Kubernetes TLS and SSH banner passed")
            return
        except (OSError, http.client.HTTPException):
            time.sleep(2)
    raise SystemExit("listener check failed")


if __name__ == "__main__":
    try:
        {"inspect": inspect, "probe": probe}[sys.argv[1]]()
    except Exception:
        raise SystemExit("drill failed without exposing exception details") from None
