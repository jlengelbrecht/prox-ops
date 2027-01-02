"""One commissioned synthetic batch. Only a local decision record can be emitted."""

import fcntl
import json
import os
import secrets
import sqlite3
import stat
import time
from collections.abc import Callable
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path

import correlation
import decision
import reinspect
import revalidate
import whole
from sources import require, sha

# Bound the entire confirmation round, including the last independent read.
ROUND_SECONDS = 30


def _links(raw):
    require(type(raw) is bytes and len(raw) <= 65536)
    links = correlation.correlate(raw)
    doc = json.loads(raw)
    require(all(links.values()))
    for group in ("requests", "grabs", "completions"):
        require(len(doc[group]) == len(links))
    return links


@contextmanager
def _exclusive(path):
    # Never open a second descriptor to the database here. Closing it on
    # lock contention would release SQLite's process-wide POSIX locks.
    lock = os.open(path.parent, whole.DIRECTORY)
    try:
        require(not os.fstat(lock).st_mode & 0o077)
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        st = path.lstat()
        require(
            stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and not st.st_mode & 0o077
        )
        with closing(
            sqlite3.connect(path.resolve().as_uri() + "?mode=rw", uri=True, timeout=0)
        ) as db:
            db.execute("PRAGMA synchronous=FULL")
            require(db.execute("PRAGMA quick_check").fetchall() == [("ok",)])
            yield db
    finally:
        os.close(lock)


def commission(path, feed, *, engine, pack):
    """Call once for a new verified batch. Missing state is never auto-created."""
    require(_links(feed))
    require(not path.parent.stat().st_mode & 0o077)
    with path.open("xb") as stream:
        os.fchmod(stream.fileno(), 0o600)
    with _exclusive(path) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            "CREATE TABLE batch(active BLOB NOT NULL, pending BLOB, engine TEXT NOT NULL, pack TEXT NOT NULL)"
        )
        db.execute(
            "CREATE TABLE simulated(attempt TEXT PRIMARY KEY, binding TEXT NOT NULL, feed TEXT NOT NULL, at REAL NOT NULL)"
        )
        db.execute("INSERT INTO batch VALUES (?,NULL,?,?)", (feed, engine, pack))
    fd = os.open(path.parent, whole.DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _state(db):
    (row,) = db.execute("SELECT active,pending,engine,pack FROM batch").fetchall()
    return row


@dataclass(frozen=True)
class Gate:
    """Trusted adapters supply installed feed digest, staged headers and source reads."""

    path: Path
    headers: dict
    installed: Callable
    snapshot: Callable

    def _sweep(self, db, active, last=None):
        links = _links(active)
        require(self.installed() == sha(active))
        if last is not None:
            links[last] = links.pop(last)
        headers = {k: self.headers[k] for k in links}
        # Reserve the write before a remote observation. An audit reader
        # cannot then prevent us from committing a known withdrawal.
        with db:
            db.execute("BEGIN EXCLUSIVE")
            updated, _ = revalidate.check_sources(
                active, headers, self.snapshot, first_failure=True
            )
            if updated == active:
                return False
            db.execute("UPDATE batch SET pending=?", (updated,))
        return True

    def reconcile(self, exchange):
        """Resolve interrupted exchanges by readback, then scan until stable.

        exchange must be an exclusive, bounded compare-and-replace. Never resume
        until the previous writer has stopped and its IO has settled.
        """
        with _exclusive(self.path) as db:
            while True:
                active, pending, _, _ = _state(db)
                if pending is None:
                    if self._sweep(db, active):
                        continue
                    require(self.installed() == sha(active))
                    _links(active)
                    return active
                previous = _links(active)
                remaining = _links(pending)
                require(remaining.keys() < previous.keys())
                require(all(previous[k] == v for k, v in remaining.items()))
                require(json.loads(active)["at"] == json.loads(pending)["at"])
                actual = self.installed()
                if actual == sha(active):
                    _links(pending)
                    require(exchange(active, pending) is True)
                else:
                    require(actual == sha(pending))
                require(self.installed() == sha(pending))
                _links(pending)
                with db:
                    db.execute("UPDATE batch SET active=pending, pending=NULL")
                # A surviving job can change during the exchange. Always reread.

    def record(self, attempt, evidence, confirm):
        """Consume one live confirmation directly into the simulated publisher.

        evidence(attempt) returns the verified intake
        snapshot and fresh reinspect.Evidence. The caller owns the snapshot.
        confirm(attempt, challenge) must freshly verify controller authority,
        active pin and clear quarantine, then echo the challenge and pin.
        Every error means stop. No bearer token or transferable grant is returned.
        """
        with _exclusive(self.path) as db:
            active, pending, engine, pack = _state(db)
            require(pending is None)
            link = _links(active).get(attempt)
            require(link and self.installed() == sha(active))
            require(
                not db.execute(
                    "SELECT 1 FROM simulated WHERE attempt=?", (attempt,)
                ).fetchone()
            )
            start, wall = time.monotonic(), time.time()
            intake, item = evidence(attempt)
            require(item.attempt == attempt)
            require(item.pinned == correlation.commitment(link, engine, pack))
            header = self.headers[attempt]
            require(sha(header) == link[3]["manifest"])
            binding = decision.bind(
                header.decode(), intent=item.pinned, engine=engine, pack=pack
            )
            require(not self._sweep(db, active, last=attempt))
            challenge = secrets.token_hex(16)
            require(confirm(attempt, challenge) == (challenge, item.pinned))
            # A source may have changed while the controller was answering.
            require(not self._sweep(db, active, last=attempt))
            require(self.installed() == sha(active))
            result = decision.evaluate(
                intake,
                frozen=binding,
                current=binding,
                av=item.av,
                reports=item.reports,
                quarantined=item.quarantined,
            )
            require(result["disposition"] == "candidate")
            feed_at = json.loads(active)["at"]
            earliest, deadline = reinspect.intersect_databases(
                max(
                    wall, feed_at, max(json.loads(raw)["at"] for _, raw in item.reports)
                ),
                min(
                    feed_at + correlation.MAX_AGE,
                    result["expires"],
                    wall + ROUND_SECONDS,
                ),
                item,
            )
            with db:
                # Never wait for an audit reader after checking the clock.
                db.execute("BEGIN EXCLUSIVE")
                stamp = time.time()
                require(earliest <= stamp < deadline)
                db.execute(
                    "INSERT INTO simulated VALUES (?,?,?,?)",
                    (attempt, result["binding"], sha(active), stamp),
                )
                # Last check inside the transaction. A timeout rolls back the record.
                require(0 <= time.monotonic() - start < ROUND_SECONDS)
                require(stamp <= time.time() < deadline)
