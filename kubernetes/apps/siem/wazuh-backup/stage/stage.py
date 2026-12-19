"""Package the read-only manager state without granting repository access."""
from contextlib import closing
import fcntl
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import tarfile
import tempfile

DIRECTORIES = ("api", "etc", "queue", "audit-feed", "filebeat", "logs")
# Certificates and notification heartbeats must be regenerated.
SKIP = {"api/ssl/server.key", "api/ssl/server.crt", "api/admin.json"}


def fingerprint(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise ValueError
    return info.st_dev, info.st_ino, info.st_ctime_ns, info.st_size


def database_copy(path, work, wal_mode):
    target = work / "sqlite"
    wal = Path(str(path) + "-wal")
    shm = Path(str(path) + "-shm")
    journal = Path(str(path) + "-journal")
    with tempfile.TemporaryDirectory(dir=work) as scratch:
        url = path.as_uri() + "?mode=ro"
        # A closed WAL database may need to recreate sidecars. Never use
        # immutable mode against live state or ignore a committed WAL.
        if wal_mode and (not fingerprint(wal) or not fingerprint(shm)):
            private = Path(scratch) / "db"
            files = (path, wal, journal)
            before = [fingerprint(p) for p in files]
            for src, version, suffix in zip(files, before, ("", "-wal", "-journal")):
                if version is not None:
                    with os.fdopen(os.open(src, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream, \
                            Path(str(private) + suffix).open("xb") as dest:
                        shutil.copyfileobj(stream, dest)
            if not before[0] or before != [fingerprint(p) for p in files]:
                raise ValueError
            url = private.as_uri() + "?mode=rw"
        with closing(sqlite3.connect(url, uri=True)) as live, closing(sqlite3.connect(target)) as copy:
            live.execute("PRAGMA trusted_schema=OFF")
            live.backup(copy, pages=256)
            copy.execute("PRAGMA trusted_schema=OFF")
            if copy.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                raise ValueError
    return target


def add(out, path, name, work):
    if name in SKIP:
        return
    info = out.gettarinfo(str(path), arcname=name)
    if info is None or info.isfifo() or info.isdev():
        return
    if info.isdir():
        out.addfile(info)
        for child in sorted(path.iterdir()):
            add(out, child, name + "/" + child.name, work)
    elif info.isfile():
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as source:
            if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                raise ValueError
            if source.read(16) == b"SQLite format 3\x00":
                # Take a logical online copy including committed WAL changes.
                target = database_copy(path, work, source.read(4)[2:] == b"\x02\x02")
                info.size = target.stat().st_size
                with target.open("rb") as stream:
                    out.addfile(info, stream)
                target.unlink()
            else:
                if name.endswith(("-wal", "-shm", "-journal")):
                    base = path.with_name(path.name.rsplit("-", 1)[0])
                    if base.is_file() and not base.is_symlink():
                        with base.open("rb") as db:
                            if db.read(16) == b"SQLite format 3\x00":
                                return
                source.seek(0)
                out.addfile(info, source)
    # Never follow manager links or read sockets, pipes and device nodes.


def archive(source, stage):
    with (stage / ".lock").open("a") as lock:
        # Wait for an overlapping commissioning or scheduled run. The Job's
        # active deadline bounds lock acquisition and SQLite backup time.
        fcntl.flock(lock, fcntl.LOCK_EX)
        # Recover only this writer's scratch files after a killed attempt.
        for path in stage.glob(".building-*"):
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
        with tempfile.TemporaryDirectory(dir=stage, prefix=".building-") as directory:
            work = Path(directory)
            temp = work / "manager.tar"
            with temp.open("xb") as stream:
                with tarfile.open(fileobj=stream, mode="w") as out:
                    for name in DIRECTORIES:
                        path = source / name
                        if path.is_symlink() or not path.is_dir():
                            raise ValueError
                        add(out, path, name, work)
                stream.flush()
                os.fchmod(stream.fileno(), 0o440)
                os.fsync(stream.fileno())
            temp.replace(stage / "manager.tar")


if __name__ == "__main__":
    os.umask(0o027)
    try:
        archive(Path("/source"), Path("/stage"))
    except Exception:
        raise SystemExit("manager archive failed") from None
    print("manager archive complete", flush=True)
