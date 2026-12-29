"""Client-local completion adapters for the isolated synthetic pilot."""
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import time

MAX = 32 * 1024**2
CATEGORIES = {"q": ("tv-sonarr", "radarr"), "sab": ("sonarr", "radarr")}
STATES = {"q": "stopped-no-upload", "sab": "completed-extracted"}
ID = re.compile("[0-9a-f]{32}")


def require(ok):
    if not ok:
        raise ValueError("held")


def sha(data):
    return hashlib.sha256(data).hexdigest()


def stable(root, parts, limit):
    # Descriptor-relative traversal. Never follow a link or open a FIFO for data.
    require(parts and all(part not in ("", ".", "..") and "/" not in part for part in parts))
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent = os.open(root, flags)
    try:
        for part in parts[:-1]:
            child = os.open(part, flags, dir_fd=parent)
            os.close(parent)
            parent = child
        name = parts[-1]
        first = os.stat(name, dir_fd=parent, follow_symlinks=False)
        require(stat.S_ISREG(first.st_mode) and first.st_nlink == 1 and 0 < first.st_size <= limit)
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(fd, "rb") as f:
            require(os.path.samestat(first, os.fstat(fd)))
            data = f.read(first.st_size + 1)
            last = os.stat(name, dir_fd=parent, follow_symlinks=False)
            require(os.path.samestat(first, last) and last.st_nlink == 1)
            require(first.st_size == len(data) == last.st_size)
            require(first.st_ctime_ns == last.st_ctime_ns and first.st_mtime_ns == last.st_mtime_ns)
            return data
    finally:
        os.close(parent)


def commit(target, data):
    tmp = target.with_name("." + target.name)
    with tmp.open("xb") as f:
        f.write(data)
        f.flush()
        os.fchmod(f.fileno(), 0o644)
        os.fsync(f.fileno())
    os.link(tmp, target)
    tmp.unlink()
    fd = os.open(target.parent, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def submit(drop, client, generation, identity, category, filename, data):
    require(ID.fullmatch(generation) and identity and category in CATEGORIES[client])
    require(0 < len(data) <= MAX)
    key = sha(json.dumps([client, generation, identity]).encode())[:32]
    header = dict(attempt=key, source=client, category=category, state=STATES[client],
                  count=1, size=len(data), digest=sha(data), at=int(time.time()),
                  kind="mp4" if filename.suffix.lower() == ".mp4" else "bin")
    commit(drop / key, json.dumps(header, sort_keys=True).encode() + b"\n" + data)
    return key


def torrent(root, drop, generation, identity, status, files, stop):
    # The controller supplies a dedicated client's local API callbacks. Stop
    # before validation so a rejected file cannot stay active by this path.
    stop(identity)
    for _ in range(40):
        if status(identity)["state"] == "stoppedUP":
            break
        time.sleep(0.25)
    else:
        raise TimeoutError("hold")

    def snapshot():
        row = status(identity)
        require(row["hash"] == identity and row["state"] == "stoppedUP")
        require(row["progress"] == 1 and row["amount_left"] == 0 and row["uploaded"] == 0)
        item, = files(identity)
        require(item["priority"] > 0 and item["progress"] == 1)
        p = Path(row["content_path"])
        require(p.parent == root and item["name"] == p.name and p.name not in (".", ".."))
        require(row["size"] == item["size"])
        return p, row["category"], item["size"]

    path, category, size = snapshot()
    data = stable(root, (path.name,), MAX)
    require(len(data) == size and snapshot() == (path, category, size))
    return submit(drop, "q", generation, identity, category, path, data)


def usenet(root, drop, generation, identity, history, queued):
    def snapshot():
        row = history(identity)
        require(row["nzo_id"] == identity and row["status"] == "Completed" and not queued(identity))
        cat = row["category"]
        require(cat in CATEGORIES["sab"])
        base = root / "NZB" / "Complete" / cat
        reported = Path(row["storage"])
        relative = reported.relative_to(base).parts
        require(1 <= len(relative) <= 2 and ".." not in relative)
        path = base / relative[0]
        job_root = path
        # Accept only one file or one flat single-member job directory.
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        fd = os.open(root, flags)
        try:
            for part in ("NZB", "Complete", cat):
                child = os.open(part, flags, dir_fd=fd)
                os.close(fd)
                fd = child
            if stat.S_ISDIR(os.stat(path.name, dir_fd=fd, follow_symlinks=False).st_mode):
                child = os.open(path.name, flags, dir_fd=fd)
                try:
                    with os.scandir(child) as entries:
                        entry, = entries
                        path = path / entry.name
                finally:
                    os.close(child)
        finally:
            os.close(fd)
        require(reported == job_root or reported == path)
        return path, cat

    path, category = snapshot()
    data = stable(root, path.relative_to(root).parts, MAX)
    require(snapshot() == (path, category))
    return submit(drop, "sab", generation, identity, category, path, data)
