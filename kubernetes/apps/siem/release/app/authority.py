"""One-use release to a private synthetic handoff spool. Never a library writer."""
import hashlib
import itertools
import json
import os
from pathlib import Path
import sqlite3
import sys
import time

# Isolated Python ignores the script directory. Both modules are projected read-only.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from inspect_job import JOB, MAX_SIZE, TTL, fresh, mp4_brand, read, require, sync_directory

PACK = "c340a8a0b7593f6a3cc88d70c2402b63df42d8394d18c0b7ffe650800da547fb"
POLICY = "synthetic-mp4-v1"
ROOT = Path("/")
BEAT = Path("/tmp/ready")


def clock():
    return int(time.time())


def decode(raw):
    def unique(pairs):
        result = dict(pairs)
        require(len(result) == len(pairs))
        return result

    result = json.loads(raw, object_pairs_hook=unique)
    require(type(result) is dict)
    return result


def ledger():
    path = ROOT / "state" / "decisions.db"
    db = sqlite3.connect(path)
    db.execute("PRAGMA synchronous=FULL")
    db.execute("PRAGMA secure_delete=ON")
    db.execute("""CREATE TABLE IF NOT EXISTS decisions(
        attempt TEXT PRIMARY KEY, job TEXT NOT NULL, digest TEXT NOT NULL,
        policy TEXT NOT NULL, route TEXT, decided INTEGER NOT NULL, expires INTEGER,
        outcome TEXT NOT NULL, proof TEXT NOT NULL, isolated BLOB)""")
    require(db.execute("PRAGMA quick_check").fetchone() == ("ok",))
    return db


def validate(job, data, request, av, report):
    now = clock()
    require(set(request) == {"job", "route", "policy", "until", "action"})
    require(request["job"] == job and request["policy"] == POLICY)
    require(request["action"] == "release" and request["route"] in ("q", "sab"))
    require(job.endswith(".mp4") and mp4_brand(data))
    require(set(av) == {"job", "at", "bytes", "av", "database", "freshness"})
    require(set(report) == set(av) | {"pack", "result", "media", "yara", "expires"})
    for item in (av, report):
        require(item["job"] == job and type(item["bytes"]) is int and item["bytes"] == len(data))
        require(item["freshness"] == "verified" and item["av"] == "ok")
        require(type(item["at"]) is int)
    require(type(report["expires"]) is int and report["expires"] == av["at"] + TTL)
    require(av["at"] <= report["at"] <= now < report["expires"])
    require(type(request["until"]) is int and now < request["until"] <= report["expires"])
    require(report["database"] == av["database"] and type(av["database"]) is str)
    require(fresh(av["database"]).startswith("ClamAV 1.5.5/"))
    require(report["pack"] == PACK and report["result"] == "candidate")
    require(report["media"] == "valid" and report["yara"] == "no-hit")


def owned(path, limit, uid):
    before = path.lstat()
    require(before.st_uid == uid and not before.st_mode & 0o022)
    data = read(path, limit)
    after = path.lstat()
    require(os.path.samestat(before, after) and before.st_ctime_ns == after.st_ctime_ns)
    return data


def decide(job, data, digest):
    # A separate trusted writer submits only after the final verdict. Missing
    # evidence at that point is terminal. Read both even if one is damaged.
    records = []
    proof = hashlib.sha256()
    for folder, uid in (("requests", 1002), ("av", 100), ("reports", 1000)):
        try:
            path = ROOT / folder / job
            raw = owned(path, 2048, uid)
            proof.update(len(raw).to_bytes(4, "big") + raw)
            records.append(decode(raw))
        except (ValueError, OSError, RecursionError):
            proof.update(bytes(4))
            records.append({})
    request, av, report = records
    outcome, route, expires = "hold", None, None
    if av.get("av") == "detected" or report.get("av") == "detected" or report.get("result") == "quarantine":
        outcome = "quarantine"
    elif digest == JOB.fullmatch(job)[2]:
        try:
            validate(job, data, request, av, report)
        except (ValueError, TypeError, KeyError, OverflowError):
            pass
        else:
            outcome, route, expires = "reserved", request["route"], request["until"]
    return outcome, route, expires, proof.hexdigest()


def emit(job, data, route, expires):
    # Only an already spent authorization reaches this volume. Readers ignore
    # hidden or multiply linked entries and independently verify the envelope.
    out = ROOT / "outbox"
    temp = out / ("." + job)
    final = out / job
    header = dict(job=job, route=route, policy=POLICY, expires=expires, size=len(data))
    with temp.open("xb") as stream:
        stream.write(json.dumps(header, sort_keys=True).encode() + b"\n")
        stream.write(data)
        stream.flush()
        os.fchmod(stream.fileno(), 0o440)
        os.fsync(stream.fileno())
    require(clock() < expires)
    os.link(temp, final)
    temp.unlink()
    sync_directory(out)


def process(db, job):
    attempt = JOB.fullmatch(job)[1]
    if db.execute("SELECT 1 FROM decisions WHERE attempt=?", (attempt,)).fetchone():
        return
    path = ROOT / "inbox" / job
    try:
        data = owned(path, MAX_SIZE, 568)
    except (OSError, ValueError):
        # Never promote a later replacement under this same generation.
        data = None
    if data is None:
        digest, outcome, route, expires, proof = "", "missing", None, None, ""
    else:
        digest = hashlib.sha256(data).hexdigest()
        outcome, route, expires, proof = decide(job, data, digest)
    with db:
        db.execute("INSERT INTO decisions VALUES (?,?,?,?,?,?,?,?,?,?)",
                   (attempt, job, digest, POLICY, route, clock(), expires, outcome, proof,
                    None if outcome == "reserved" else data))
    if outcome == "reserved":
        # A crash leaves the reservation spent. Never retry uncertain delivery.
        emit(job, data, route, expires)
        outcome = "issued"
        with db:
            db.execute("UPDATE decisions SET outcome=? WHERE attempt=?", (outcome, attempt))
    print(json.dumps(dict(event="release_decision", result=outcome)), flush=True)


def cycle(db):
    require(not db.execute("SELECT 1 FROM decisions WHERE outcome='reserved' LIMIT 1").fetchone())
    with os.scandir(ROOT / "requests") as it:
        jobs = [item.name for item in itertools.islice(it, 65)]
    require(len(jobs) <= 64)
    names = [name for name in jobs if JOB.fullmatch(name)]
    require(len({name[:32] for name in names}) == len(names))
    for job in sorted(names):
        process(db, job)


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
        except (sqlite3.Error, OSError, ValueError):
            BEAT.unlink(missing_ok=True)
            print(json.dumps(dict(event="release_unavailable")), flush=True)
            time.sleep(15)
        time.sleep(3)
