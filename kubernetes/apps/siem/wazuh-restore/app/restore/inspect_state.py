"""Validate two read-only Restic restores. Never extract paths from the tar."""
from contextlib import closing
from datetime import datetime
import hashlib
import json
from pathlib import Path
import re
import shutil
import sqlite3
import tarfile
import time

RULE_HASH = "bd883907d981dceff4dbc2431c4fd14cd662b4079ca4ff8e57b460a4ee3df25b"
RULE = "etc/rules/kubernetes_rules.xml"
DATABASES = {"api/security/rbac.db": "users", "queue/db/global.db": "agent"}


def require(value, name):
    if not value:
        raise SystemExit(name + " failed")


def age(timestamp, name):
    seconds = int(time.time() - timestamp)
    require(0 <= seconds < 8 * 3600, name)
    print(name, "age_seconds", seconds, flush=True)


def database(source, table, tmp):
    # Use fixed output names only. Each database is a logical SQLite backup.
    dest = tmp / (table + ".db")
    with dest.open("xb") as output:
        shutil.copyfileobj(source, output)
    with closing(sqlite3.connect(dest.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA query_only=ON")
        require(db.execute("PRAGMA integrity_check").fetchall() == [("ok",)], "integrity")
        rows = db.execute("SELECT count(*) FROM " + table).fetchone()[0]
        require(rows > 0, table)
        print(table, rows, flush=True)
    dest.unlink()


def journal(source):
    for row in source:
        if not row.endswith(b"\n"):
            break  # Journal.recover discards an interrupted final write.
        event = json.loads(row)
        for key, syntax in (("auditTimeNs", r"[0-9]{19}"), ("code", r"40[13]|101|2[0-9]{2}"),
                            ("auditID", r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}")):
            require(isinstance(event.get(key), str) and re.fullmatch(syntax, event[key]), "journal schema")
        yield int(event["auditTimeNs"]) // 10**9


def inspect(archive, scratch, handoff):
    required = {RULE, *DATABASES, "audit-feed/kubernetes-audit.json", "etc/ossec.conf"}
    found = set()
    events = latest = 0
    with tarfile.open(archive, mode="r|") as bundle:
        for member in bundle:
            name = member.name
            require(member.isdir() or member.isfile(), "file type")
            if not member.isfile():
                continue
            if name in required:
                require(name not in found, "duplicate")
                found.add(name)
            if name in DATABASES:
                database(bundle.extractfile(member), DATABASES[name], scratch)
            elif name == RULE:
                require(0 < member.size < 65536, "rules size")
                data = bundle.extractfile(member).read()
                require(hashlib.sha256(data).hexdigest() == RULE_HASH, "rules version")
                (handoff / "kubernetes_rules.xml").write_bytes(data)
            elif name in ("audit-feed/kubernetes-audit.json", "audit-feed/kubernetes-audit.previous"):
                for stamp in journal(bundle.extractfile(member)):
                    latest = max(latest, stamp)
                    events += 1
            elif name.startswith("filebeat/registry/"):
                found.add("registry")
            elif name.startswith("logs/alerts/"):
                found.add("alerts")
    require(required.union({"registry", "alerts"}) <= found and events and latest, "state")
    print("audit_records", events, "last_source_epoch", latest, flush=True)


def main():
    for part in ("native", "state"):
        records = json.loads(Path("/meta", part).read_bytes())
        require(len(records) == 1 and records[0]["hostname"] == "volsync", "selection")
        age(datetime.fromisoformat(records[0]["time"]).timestamp(), part)
    archive = Path("/state/manager.tar")
    require(archive.is_file() and not archive.is_symlink(), "archive")
    age(archive.stat().st_mtime, "manager")
    inspect(archive, Path("/scratch"), Path("/rules"))
    print("manager verification passed", flush=True)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        raise SystemExit("manager verification failed") from None
