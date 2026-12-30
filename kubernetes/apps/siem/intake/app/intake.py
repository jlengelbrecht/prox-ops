"""Offline, at-most-once intake from separate synthetic client drops."""
import itertools
import json
import os
from pathlib import Path
import sqlite3
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
import whole
from sources import CATEGORIES, ID, MAX, STATES, commit, require, sha, stable

ROOT = Path("/")
BEAT = Path("/tmp/ready")


def ledger():
    db = sqlite3.connect(ROOT / "state" / "intake.db")
    db.execute("PRAGMA synchronous=FULL")
    db.execute("""CREATE TABLE IF NOT EXISTS intake(
        attempt TEXT PRIMARY KEY, source TEXT NOT NULL, submitted INTEGER NOT NULL,
        outcome TEXT NOT NULL, job TEXT)""")
    db.execute("""CREATE TABLE IF NOT EXISTS batches(
        attempt TEXT PRIMARY KEY, manifest TEXT NOT NULL)""")
    require(db.execute("PRAGMA quick_check").fetchone() == ("ok",))
    return db


def decode(raw, source, attempt):
    line, sep, payload = raw.partition(b"\n")
    require(sep and len(line) <= 1024 and 0 < len(payload) <= MAX)
    h = json.loads(line)
    require(type(h) is dict and json.dumps(h, sort_keys=True).encode() == line)
    require(set(h) == {"attempt", "source", "category", "state", "count", "size", "digest", "at", "kind"})
    require(h["attempt"] == attempt and h["source"] == source)
    require(h["state"] == STATES[source] and h["category"] in CATEGORIES[source])
    require(type(h["count"]) is int and h["count"] == 1)
    require(type(h["size"]) is int and h["size"] == len(payload))
    now = int(time.time())
    require(type(h["at"]) is int and now - 900 < h["at"] <= now + 5)
    require(h["kind"] in ("mp4", "bin") and h["digest"] == sha(payload))
    return attempt + "-" + h["digest"] + "." + h["kind"], payload


def process(db, source, attempt, slots):
    if db.execute("SELECT 1 FROM intake WHERE attempt=?", (attempt,)).fetchone():
        return 0
    manifest = None
    try:
        raw = stable(ROOT / source, (attempt,), whole.BATCH + whole.HEADER + 6)
        if raw.startswith(whole.MAGIC):
            manifest, jobs = whole.decode(raw, source, attempt)
        else:
            job, data = decode(raw, source, attempt)
            jobs = {job: data}
    except (ValueError, RecursionError):
        jobs = {}
    # No writes until every member is validated. Reserve the parent and all
    # children together so a crash after any link cannot cause partial replay.
    require(len(jobs) <= slots)
    result = "reserved" if jobs else "hold"
    now = int(time.time())
    with db:
        if manifest:
            db.execute("INSERT INTO batches VALUES (?,?)", (attempt, manifest))
            db.execute("INSERT INTO intake VALUES (?,?,?,?,NULL)", (attempt, source, now, result))
        elif not jobs:
            db.execute("INSERT INTO intake VALUES (?,?,?,?,NULL)", (attempt, source, now, result))
        for name in jobs:
            db.execute("INSERT INTO intake VALUES (?,?,?,?,?)", (name[:32], source, now, result, name))
    if jobs:
        for name, data in jobs.items():
            commit(ROOT / "inbox" / name, data)
        result = "submitted"
        with db:
            db.executemany("UPDATE intake SET outcome=? WHERE attempt=?",
                           [(result, key) for key in {attempt, *(name[:32] for name in jobs)}])
    print(json.dumps(dict(event="intake", outcome=result, source=source, files=len(jobs))), flush=True)
    return len(jobs)


def bounded(folder):
    with os.scandir(folder) as entries:
        names = [item.name for item in itertools.islice(entries, 65)]
    require(len(names) <= 64)
    return names


def cycle(db):
    require(not db.execute("SELECT 1 FROM intake WHERE outcome='reserved' LIMIT 1").fetchone())
    pending = []
    seen = set()
    for source in CATEGORIES:
        for name in bounded(ROOT / source):
            if ID.fullmatch(name):
                require(name not in seen)
                seen.add(name)
                if db.execute("SELECT 1 FROM intake WHERE attempt=?", (name,)).fetchone():
                    continue
                if (ROOT / source / name).lstat().st_nlink == 1:
                    pending.append((source, name))
    require(len(pending) <= 16)
    existing = bounded(ROOT / "inbox")
    for job in existing:
        require(db.execute("SELECT 1 FROM intake WHERE attempt=? AND job=? AND outcome='submitted'",
                           (job[:32], job)).fetchone())
    slots = 64 - len(existing)
    for source, name in pending:
        slots -= process(db, source, name, slots)


if __name__ == "__main__":
    if sys.argv[1:] == ["health"]:
        sys.exit(0 if BEAT.exists() and 0 <= time.time() - BEAT.stat().st_mtime < 120 else 1)
    os.umask(0o077)
    BEAT.unlink(missing_ok=True)
    connection = ledger()
    while True:
        try:
            cycle(connection)
            BEAT.touch()
        except (OSError, ValueError, sqlite3.Error):
            BEAT.unlink(missing_ok=True)
            print(json.dumps(dict(event="intake_unavailable")), flush=True)
            time.sleep(12)
        time.sleep(3)
