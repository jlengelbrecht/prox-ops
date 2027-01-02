"""Read-only synthetic JOB2 observations. No per-job output or release authority."""

import itertools
import json
import os
import sqlite3
import stat
import sys
import time
from collections import Counter
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import decision
import inspect_job
import whole
from sources import CATEGORIES, ID, MAX, require, sha

ROOT = Path("/")
SUMMARY = Path("/tmp/summary.json")
ENGINE = "ClamAV 1.5.5"
PACK = "c340a8a0b7593f6a3cc88d70c2402b63df42d8394d18c0b7ffe650800da547fb"
OWNERS = {"inbox": 568, "av": 100, "reports": 1000}
INTERVAL = 30
INVALID = (OSError, ValueError, TypeError, KeyError, RecursionError)


def evidence(path, uid, limit):
    before = path.lstat()
    require(stat.S_ISREG(before.st_mode) and before.st_uid == uid)
    require(not before.st_mode & 0o022)
    data = inspect_job.read(path, limit)
    require(whole.fingerprint(before) == whole.fingerprint(path.lstat()))
    return data


def active():
    # Use only drop names as lookup keys. The retained ledger can grow indefinitely.
    keys = []
    for source in CATEGORIES:
        with os.scandir(ROOT / source) as entries:
            names = [e.name for e in itertools.islice(entries, inspect_job.LIMIT + 1)]
        require(len(names) <= inspect_job.LIMIT)
        keys.extend((source, n) for n in names if ID.fullmatch(n))
    require(len(keys) == len({key for _, key in keys}) <= 16)
    return sorted(keys)


def matches(source, key, header, names):
    # Compare the original JOB2 bytes with the ledger and the private inbox.
    raw = evidence(ROOT / source / key, OWNERS["inbox"], whole.BATCH + whole.HEADER + 6)
    current, jobs = whole.decode(raw, source, key)
    return (
        current == header
        and jobs.keys() == set(names)
        and all(
            evidence(ROOT / "inbox" / n, OWNERS["inbox"], MAX) == jobs[n] for n in names
        )
    )


def observe(db, source, key):
    row = db.execute("SELECT manifest FROM batches WHERE attempt=?", (key,)).fetchone()
    if not row:
        return "hold", ["no-whole-job"]
    (header,) = row
    head = json.loads(header)
    require(
        head["source"] == source and head["attempt"] == key and "profile" not in head
    )
    # This deliberately models a synthetic request with no prior quarantine.
    # Neither assumption is an authorization or evidence about a real client.
    frozen = decision.bind(
        header,
        intent=sha(b"synthetic-shadow-v1:" + header.encode()),
        engine=ENGINE,
        pack=PACK,
    )
    names = [whole.member_name(key, item) for item in head["members"]]
    records = {"av": [], "reports": []}
    for folder in records:
        for name in names:
            try:
                raw = evidence(ROOT / folder / name, OWNERS[folder], 2048)
            except INVALID:
                continue  # Missing evidence vetoes candidacy. Keep other positives.
            records[folder].append((name, raw))

    current = None
    if head["at"] + inspect_job.TTL > time.time() and all(
        len(r) == len(names) for r in records.values()
    ):
        try:
            if matches(source, key, header, names):
                current = frozen
        except INVALID:
            pass
    # No CephFS reads while holding a SQLite snapshot against the intake writer.
    with db:
        db.execute("BEGIN")
        result = decision.evaluate(
            db, frozen=frozen, current=current, quarantined=False, **records
        )
    return result["disposition"], result["reasons"]


def snapshot():
    counts = Counter(candidate=0, hold=0, quarantine=0)
    reasons = Counter()
    keys = active()
    path = (ROOT / "state/intake.db").as_uri()
    with closing(sqlite3.connect(path + "?mode=ro", uri=True, timeout=1)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("SELECT manifest FROM batches LIMIT 0")
        db.execute("SELECT outcome FROM intake LIMIT 0")
        for source, key in keys:
            try:
                outcome, codes = observe(db, source, key)
            except INVALID:
                outcome, codes = "hold", ["invalid-input"]
            counts[outcome] += 1
            reasons.update(codes)
    require(keys == active())
    return {
        "mode": "synthetic-shadow",
        "jobs": len(keys),
        "counts": counts,
        "reasons": reasons,
    }


def run():
    previous = None
    SUMMARY.unlink(missing_ok=True)
    while True:
        try:
            result = snapshot()
            tmp = SUMMARY.with_suffix(".tmp")
            tmp.write_text(
                json.dumps(dict(result, at=int(time.time())), sort_keys=True)
            )
            os.replace(tmp, SUMMARY)
        except (OSError, ValueError, sqlite3.Error):
            SUMMARY.unlink(missing_ok=True)
            result = {"mode": "synthetic-shadow", "unavailable": True}
        if previous != result:
            print(json.dumps(result, sort_keys=True), flush=True)
            previous = result
        time.sleep(INTERVAL)


if __name__ == "__main__":
    if sys.argv[1:] == ["health"]:
        sys.exit(
            0
            if SUMMARY.exists() and 0 <= time.time() - SUMMARY.stat().st_mtime < 180
            else 1
        )
    run()
