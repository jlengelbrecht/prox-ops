"""Offline pilot. Only the independent synthetic controller writes the feed."""

import json
import re
import sqlite3
import time

import whole
from sources import CATEGORIES, ID, require, sha

SCHEMA = "shadow-links-v1"
MAX_AGE = 180
TOKEN = re.compile(r"[a-zA-Z0-9_-]{1,96}")


def encode(value):
    return json.dumps(value, sort_keys=True, allow_nan=False).encode()


def index(rows, fields, key, *unique):
    require(type(rows) is list and len(rows) <= 16)
    for row in rows:
        require(type(row) is dict and set(row) == set(fields.split()))
        require(all(type(v) is str and TOKEN.fullmatch(v) for v in row.values()))
    for field in (key, *unique):
        require(len({r[field] for r in rows}) == len(rows))
    return {r[key]: r for r in rows}


def correlate(raw):
    """Join authoritative requests to explicit grabs and independent completions."""
    doc = json.loads(raw)
    require(type(doc) is dict and encode(doc) == raw)
    require(set(doc) == {"schema", "at", "requests", "grabs", "completions"})
    require(doc["schema"] == SCHEMA and type(doc["at"]) is int)
    require(0 <= time.time() - doc["at"] < MAX_AGE)
    requests = index(
        doc["requests"],
        "request manager target operation revision deletion status grab client",
        "request",
        "target",
        "grab",
    )
    grabs = index(
        doc["grabs"],
        "grab request manager target client operation revision deletion source category generation transport",
        "grab",
        "request",
        "target",
        "transport",
    )
    completed = index(
        doc["completions"],
        "client source category generation identity manifest",
        "manifest",
        "identity",
    )
    links = {}
    for c in completed.values():
        source = c["source"]
        require(source in CATEGORIES and c["category"] in CATEGORIES[source])
        require(ID.fullmatch(c["generation"]) and whole.HEX.fullmatch(c["manifest"]))
        attempt = sha(encode([source, c["generation"], c["identity"]]))[:32]
        require(attempt not in links)
        links[attempt] = None
        matches = [
            g for g in grabs.values() if g["transport"] == sha(c["identity"].encode())
        ]
        if not matches:
            continue
        (g,) = matches
        r = requests.get(g["request"])
        if not r or r["status"] != "active" or r["operation"] != "acquire":
            continue
        if any(
            r[k] != g[k]
            for k in (
                "grab",
                "manager",
                "target",
                "client",
                "operation",
                "revision",
                "deletion",
            )
        ):
            continue
        if any(g[k] != c[k] for k in ("source", "category", "client", "generation")):
            continue
        if r["manager"] != ("radarr" if c["category"] == "radarr" else "sonarr"):
            continue
        require(r["revision"].isdecimal() and int(r["revision"]) > 0)
        require(r["deletion"].isdecimal())
        links[attempt] = (
            sha(encode([r, g, c])),
            sha(encode([r["manager"], r["target"]])),
            sha(encode([r["manager"], r["grab"]])),
            c,
        )
    return links


def initialize(path):
    """Explicit one-time commissioning. Never bootstrap on loss or restart."""
    with path.open("xb"):
        pass
    db = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)
    try:
        db.executescript("""
          BEGIN;
          CREATE TABLE pins(attempt TEXT PRIMARY KEY, intent TEXT,
              target TEXT, grab TEXT UNIQUE, source TEXT, revoked INTEGER NOT NULL);
          CREATE TABLE members(job TEXT PRIMARY KEY, attempt TEXT NOT NULL REFERENCES pins,
              digest TEXT NOT NULL);
          CREATE TABLE detections(job TEXT PRIMARY KEY, digest TEXT NOT NULL, seen INTEGER NOT NULL);
          CREATE INDEX live_pins ON pins(attempt) WHERE revoked=0;
          CREATE INDEX by_content ON detections(digest);
          CREATE INDEX by_target ON pins(target);
          CREATE INDEX by_attempt ON members(attempt);
          PRAGMA user_version=1;
          COMMIT;
        """)
    finally:
        db.close()


def history(path):
    db = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=1)
    try:
        db.execute("PRAGMA synchronous=FULL")
        db.execute("PRAGMA foreign_keys=ON")
        require(db.execute("PRAGMA user_version").fetchone() == (1,))
        require(db.execute("PRAGMA quick_check").fetchone() == ("ok",))
        for table in ("pins", "members", "detections"):
            db.execute(f"SELECT 1 FROM {table} LIMIT 0")
        return db
    except Exception:
        db.close()
        raise


def commitment(link, engine, pack):
    return sha(encode([link[0], engine, pack])) if link else None


def pin(db, header, head, feed, engine, pack):
    """A lost or changed binding permanently retires this attempt."""
    key = head["attempt"]
    if feed is None:
        # Unknown on first sight cannot establish authority. Preserve an
        # existing pin through an outage, without returning a usable intent.
        with db:
            db.execute(
                "INSERT OR IGNORE INTO pins(attempt,revoked) VALUES (?,1)", (key,)
            )
        return None
    link = feed.get(key)
    intent = commitment(link, engine, pack)
    if link:
        _, target, grab, c = link
        if (c["source"], c["category"], c["manifest"]) != (
            head["source"],
            head["category"],
            sha(header.encode()),
        ):
            link = None
    with db:
        if link:
            db.execute(
                "INSERT OR IGNORE INTO pins VALUES (?,?,?,?,?,0)",
                (key, intent, target, grab, head["source"]),
            )
        row = db.execute(
            "SELECT intent,revoked FROM pins WHERE attempt=?", (key,)
        ).fetchone()
        if not row:
            db.execute("INSERT INTO pins(attempt,revoked) VALUES (?,1)", (key,))
            return None
        if not link or row[0] != intent or row[1]:
            db.execute(
                "UPDATE pins SET revoked=1 WHERE attempt=? AND revoked=0", (key,)
            )
            return None
        for item in head["members"]:
            name = whole.member_name(key, item)
            db.execute(
                "INSERT OR IGNORE INTO members VALUES (?,?,?)",
                (name, key, item["digest"]),
            )
            require(
                db.execute(
                    "SELECT attempt,digest FROM members WHERE job=?", (name,)
                ).fetchone()
                == (key, item["digest"])
            )
    return intent


def prior(db, head):
    # Quarantine identical detected bytes anywhere. Different bytes for an
    # affected target require review. Never blacklist innocent siblings.
    if any(
        db.execute(
            "SELECT 1 FROM detections WHERE digest=? LIMIT 1", (m["digest"],)
        ).fetchone()
        for m in head["members"]
    ):
        return True
    if db.execute(
        """SELECT 1 FROM pins current JOIN pins related USING(target)
        JOIN members ON members.attempt=related.attempt JOIN detections USING(digest)
        WHERE current.attempt=? LIMIT 1""",
        (head["attempt"],),
    ).fetchone():
        return None
    return False
