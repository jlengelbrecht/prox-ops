"""Whole-job snapshots for isolated completion adapters and trusted verification."""
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import time

from sources import CATEGORIES, ID, MAX, STATES, commit, require, sha

BATCH = 64 * 1024**2
STREAM = 3 * 1024**3
HEADER = 8192
MAGIC = b"JOB2\n"
HEX = re.compile("[a-f0-9]{64}")
DIRECTORY = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY


def fingerprint(s):
    return s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns, s.st_nlink, s.st_mode


def inventory(fd):
    # Include directories in the stability check and bound even empty subtrees.
    tree = {}

    def visit(parent, path):
        with os.scandir(parent) as entries:
            for item in entries:
                require(len(tree) < 32 and len(path) < 4)
                require(re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_. -]{0,127}", item.name))
                key = path + (item.name,)
                st = item.stat(follow_symlinks=False)
                tree[key] = fingerprint(st)
                if stat.S_ISDIR(st.st_mode):
                    child = os.open(item.name, DIRECTORY, dir_fd=parent)
                    try:
                        require(os.path.samestat(st, os.fstat(child)))
                        visit(child, key)
                    finally:
                        os.close(child)
                else:
                    require(stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and st.st_size > 0)

    visit(fd, ())
    files = {p: row[2] for p, row in sorted(tree.items()) if stat.S_ISREG(row[-1])}
    require(1 <= len(files) <= 8 and sum(files.values()) <= STREAM)
    require(len({"/".join(p).lower() for p in tree}) == len(tree))
    return tree, files


def open_tree(root, parts):
    fd = os.open(root, DIRECTORY)
    try:
        for part in parts:
            require(part not in ("", ".", "..") and "/" not in part)
            child = os.open(part, DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


def snapshot(root, parts, expected=None):
    """Read one dedicated job directory, never a whole category or download root."""
    require(parts)
    fd = open_tree(root, parts)
    try:
        first = fingerprint(os.fstat(fd))
        tree, files = inventory(fd)
        if expected is not None:
            require(files == expected)
        hold = sum(files.values()) > BATCH or max(files.values()) > MAX
        manifest, body = [], bytearray()
        for path, size in files.items():
            parent = os.dup(fd)
            try:
                for depth, name in enumerate(path[:-1], 1):
                    child = os.open(name, DIRECTORY, dir_fd=parent)
                    os.close(parent)
                    parent = child
                    require(fingerprint(os.fstat(parent)) == tree[path[:depth]])
                handle = os.open(path[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
                with os.fdopen(handle, "rb") as src:
                    require(fingerprint(os.fstat(handle)) == tree[path])
                    checksum = hashlib.sha256()
                    left = size
                    while left:
                        block = src.read(min(left, 1024**2))
                        require(block)
                        checksum.update(block)
                        if not hold:
                            body.extend(block)
                        left -= len(block)
                    require(not src.read(1) and fingerprint(os.fstat(handle)) == tree[path])
            finally:
                os.close(parent)
            manifest.append(dict(key=sha("/".join(path).encode()), size=size,
                                 digest=checksum.hexdigest(),
                                 kind="mp4" if path[-1].lower().endswith(".mp4") else "bin"))
        require(inventory(fd)[0] == tree)
        again = open_tree(root, parts)
        try:
            require(first == fingerprint(os.fstat(fd)) == fingerprint(os.fstat(again)))
        finally:
            os.close(again)
        return manifest, body
    finally:
        os.close(fd)


def submit(root, drop, generation, source, identity, observe):
    require(ID.fullmatch(generation) and identity)
    parts, category, expected = before = observe()
    require(category in CATEGORIES[source])
    members, body = snapshot(root, parts, expected)
    require(before == observe())
    key = sha(json.dumps([source, generation, identity]).encode())[:32]
    head = dict(attempt=key, source=source, category=category, state=STATES[source],
                at=int(time.time()), members=members)
    header = json.dumps(head, sort_keys=True).encode()
    require(len(header) <= HEADER)
    commit(drop / key, MAGIC + header + b"\n" + body)
    return key


def torrent(root, drop, generation, identity, status, files, stop):
    stop(identity)
    for _ in range(40):
        if status(identity)["state"] == "stoppedUP":
            break
        time.sleep(0.25)
    else:
        raise TimeoutError("hold")

    def observe():
        row = status(identity)
        require(row["hash"] == identity and row["state"] == "stoppedUP")
        require(row["progress"] == 1 and row["amount_left"] == row["uploaded"] == 0)
        directory = Path(row["content_path"])
        require(directory.parent == root and directory.name not in ("", ".", ".."))
        declared = {}
        for item in files(identity):
            require(item["priority"] > 0 and item["progress"] == 1)
            name, *parts = item["name"].split("/")
            key = tuple(parts)
            require(name == directory.name and key and key not in declared)
            declared[key] = item["size"]
        require(sum(declared.values()) == row["size"])
        return (directory.name,), row["category"], declared

    return submit(root, drop, generation, "q", identity, observe)


def usenet(root, drop, generation, identity, history, queued):
    def observe():
        row = history(identity)
        require(row["nzo_id"] == identity and row["status"] == "Completed" and not queued(identity))
        category = row["category"]
        require(category in CATEGORIES["sab"])
        path = Path(row["storage"])
        base = root / "NZB" / "Complete" / category
        require(path.parent == base and path.name not in ("", ".", ".."))
        return path.relative_to(root).parts, category, None

    return submit(root, drop, generation, "sab", identity, observe)


def decode(raw, source, attempt):
    require(raw.startswith(MAGIC))
    end = raw.index(b"\n", len(MAGIC), len(MAGIC) + HEADER + 1)
    header = raw[len(MAGIC):end]
    rec = json.loads(header)
    require(type(rec) is dict and json.dumps(rec, sort_keys=True).encode() == header)
    require(set(rec) == {"attempt", "source", "category", "state", "at", "members"})
    require(rec["attempt"] == attempt and rec["source"] == source)
    require(rec["category"] in CATEGORIES[source] and rec["state"] == STATES[source])
    now = int(time.time())
    require(type(rec["at"]) is int and now - 900 < rec["at"] <= now + 5)
    items = rec["members"]
    require(type(items) is list and 1 <= len(items) <= 8)
    seen = set()
    for item in items:
        require(type(item) is dict and set(item) == {"key", "digest", "kind", "size"})
        require(all(type(item[k]) is str and HEX.fullmatch(item[k]) for k in ("key", "digest")))
        require(item["key"] not in seen and item["kind"] in ("mp4", "bin"))
        seen.add(item["key"])
        require(type(item["size"]) is int and 0 < item["size"] <= STREAM)
    total = sum(i["size"] for i in items)
    require(total <= STREAM)
    pos = end + 1
    jobs = {}
    if total <= BATCH and all(i["size"] <= MAX for i in items):
        for i in items:
            part = memoryview(raw)[pos:pos+i["size"]]
            require(len(part) == i["size"] and sha(part) == i["digest"])
            jobs[member_name(attempt, i)] = part
            pos += len(part)
        require(len(jobs) == len(items))
    require(pos == len(raw))
    return header.decode(), jobs


def member_name(attempt, item):
    child = sha((attempt + item["key"]).encode())[:32]
    return child + "-" + item["digest"] + "." + item["kind"]


def eligible(frozen, current, reports, pack):
    """Additional veto for the trusted request writer. Never grants release."""
    require(frozen == current and ID.fullmatch(frozen["attempt"]))
    items = frozen["members"]
    require(1 <= len(items) <= 8 and sum(item["size"] for item in items) <= BATCH)
    expected = {member_name(frozen["attempt"], item): item for item in items}
    require(len(items) == len(expected) and set(reports) == set(expected))
    for name, item in expected.items():
        row = reports[name]
        require(row["job"] == name and row["bytes"] == item["size"] and 0 < item["size"] <= MAX)
        if (item["kind"] != "mp4" or row["pack"] != pack or row["freshness"] != "verified"
                or row["av"] != "ok" or row["yara"] != "no-hit" or row["media"] != "valid"
                or row["result"] != "candidate" or not row["at"] <= time.time() < row["expires"]):
            return False
    return True


def deliver(directory, frozen, issued):
    """Single trusted courier, private per-attempt directory, ready-only reader.

    The caller verifies the authority's envelopes and job eligibility first.
    A failed or repeated attempt leaves a spent directory, never a retry.
    """
    attempt = frozen["attempt"]
    require(ID.fullmatch(attempt))
    items = frozen["members"]
    expected = {member_name(attempt, item): item for item in items}
    require(1 <= len(items) <= 8 and len(expected) == len(items) and set(issued) == set(expected))
    require(sum(i["size"] for i in items) <= BATCH)
    slot = directory / attempt
    slot.mkdir(mode=0o755)
    pending = slot / ".pending"
    pending.mkdir(mode=0o755)
    for name, item in expected.items():
        data, expires = issued[name]
        require(item["kind"] == "mp4" and 0 < len(data) == item["size"] <= MAX)
        require(sha(data) == item["digest"] and time.time() < expires)
        commit(pending / item["key"], data)
    require(time.time() < min(expires for _, expires in issued.values()))
    pending.rename(slot / "ready")
    for folder in (slot, directory):
        fd = os.open(folder, DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
