"""Package the read-only manager state without granting repository access."""
from contextlib import closing
import fcntl
import os
from pathlib import Path
import sqlite3
import stat
import tarfile
import tempfile

DIRECTORIES = ("api", "etc", "queue", "audit-feed", "filebeat", "logs")
# Certificates and notification heartbeats must be regenerated.
SKIP = {"api/ssl/server.key", "api/ssl/server.crt", "api/admin.json"}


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
                target = work / "sqlite"
                with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as live, \
                        closing(sqlite3.connect(target)) as copy:
                    live.execute("PRAGMA trusted_schema=OFF")
                    live.backup(copy, pages=256)
                    copy.execute("PRAGMA trusted_schema=OFF")
                    if copy.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                        raise ValueError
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
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # Recover only this writer's scratch files after a killed attempt.
        for path in stage.glob(".building-*"):
            if path.is_dir() and not path.is_symlink():
                for item in path.iterdir():
                    if item.is_file() and not item.is_symlink():
                        item.unlink()
                path.rmdir()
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
